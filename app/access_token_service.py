"""Access token request, verification, quota lookup, and approval workflows."""

from __future__ import annotations

import logging
import secrets

from fastapi import HTTPException

from app.schemas import QuotaResponse
from app import quota_service
from common.db import get_conn, put_conn
from common.mail import send_quota_upgraded, send_token_email

logger = logging.getLogger(__name__)


def verify_token(token: str) -> dict:
    """Validate a bearer token and return its access-token record."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, email, quota, used, status, notified, tier, unlimited
            FROM access_tokens
            WHERE token = %s
            """,
            (token,),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            raise HTTPException(status_code=401, detail="无效的 Token")

        token_id, email, quota, used, status, notified, tier, unlimited = row
        cur.close()
        return {
            "id": int(token_id),
            "email": email,
            "token": token,
            "quota": int(quota),
            "used": int(used),
            "status": str(status or ""),
            "notified": bool(notified),
            "tier": int(tier),
            "unlimited": bool(unlimited),
        }
    finally:
        put_conn(conn)


_RESENT_MESSAGE_BY_STATUS = {
    "active": "Token 已重新发送至邮箱",
    "pending": "额度已耗尽，正在等待审批，原 Token 已重新发送至邮箱",
    "capped": "已达最高额度上限，原 Token 已重新发送至邮箱",
}


def request_access_token(email: str) -> dict:
    """Send the email its access token: the one it has, or a new one when it has none.

    An email keeps its token when the quota is used up: a new token would start again at the first tier without the
    approval that the next tier takes.
    """
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT token, quota, used, unlimited, tier
            FROM access_tokens
            WHERE email = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (email,),
        )
        existing = cur.fetchone()
        if existing:
            token, quota, used, unlimited, tier = existing
            remaining = int(quota) if unlimited else max(int(quota) - int(used), 0)
            status = quota_service.status_from_reservation(
                {"unlimited": unlimited, "remaining": remaining, "tier": tier})
            message, record_id = _RESENT_MESSAGE_BY_STATUS[status], None
        else:
            token, remaining = secrets.token_urlsafe(32), quota_service.DEFAULT_QUOTA
            cur.execute(
                "INSERT INTO access_tokens (email, token, quota) VALUES (%s, %s, %s) RETURNING id",
                (email, token, remaining),
            )
            record_id = cur.fetchone()[0]
            conn.commit()
            logger.info("new access token issued: %s (id=%s)", email, record_id)
            message = "Token 已发送至邮箱"
        cur.close()
    except Exception as e:
        conn.rollback()
        logger.error("creating access token failed: %s", e)
        raise HTTPException(status_code=500, detail="服务异常，请稍后重试")
    finally:
        put_conn(conn)

    # A token whose mail failed stays stored, so the next request sends the same one.
    if not send_token_email(email, token, remaining):
        raise HTTPException(status_code=503, detail="邮件发送失败，请稍后重试")
    return {"message": message, "request_id": record_id}


def find_quota(token: str) -> QuotaResponse | None:
    """Return token quota usage and status, or None when the token does not exist."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT quota, used, status, unlimited FROM access_tokens WHERE token = %s",
            (token,),
        )
        row = cur.fetchone()
        cur.close()
        if not row:
            return None
        quota, used, status, unlimited = row
        return QuotaResponse(
            quota=int(quota),
            used=int(used),
            remaining=max(int(quota - used), 0),
            status=str(status or ""),
            unlimited=bool(unlimited),
        )
    finally:
        put_conn(conn)


def get_quota(token: str) -> QuotaResponse:
    """Return token quota usage and status."""
    result = find_quota(token)
    if result is None:
        raise HTTPException(status_code=404, detail="Token 不存在")
    return result


def approve_access_request(record_id: int, tier: int) -> tuple[str, int]:
    """Approve a pending quota request for the tier embedded in the signed link."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT email, tier FROM access_tokens WHERE id = %s",
            (record_id,),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            return "<h2>记录不存在</h2>", 404

        email, current_tier = row
        current_tier = int(current_tier)
        requested_tier = int(tier)
        if current_tier >= quota_service.TOP_TIER:
            cur.close()
            return f"<h2>{email}</h2><p>已达最高额度档位。</p>", 200
        if current_tier != requested_tier:
            cur.close()
            return f"<h2>{email}</h2><p>审批链接已失效或已批准。</p>", 409

        next_tier = current_tier + 1
        new_quota = quota_service.QUOTA_TIERS[next_tier]
        cur.execute(
            """
            UPDATE access_tokens
            SET tier = %s, quota = %s, status = 'active', notified = FALSE, upgraded_at = NOW()
            WHERE id = %s
            """,
            (next_tier, new_quota, record_id),
        )
        conn.commit()
        cur.close()

        is_notified = send_quota_upgraded(email, new_quota)
        logger.info("%s quota upgraded to tier=%s quota=%s", email, next_tier, new_quota)
        notice = "通知邮件已发送" if is_notified else "通知邮件发送失败，请另行告知用户"
        return f"<h2>{email}</h2><p>额度已提升至 {new_quota} 次，{notice}。</p>", 200
    except Exception as e:
        conn.rollback()
        logger.error("approval handling failed: %s", e)
        return f"<h2>处理失败</h2><p>{e}</p>", 500
    finally:
        put_conn(conn)
