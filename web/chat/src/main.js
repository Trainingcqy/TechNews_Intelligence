import { createApp } from "vue";
import App from "./App.vue";
import "./styles.css";
import { ripple } from "./ripple";
import { tip } from "./tooltip";

createApp(App).directive("tip", tip).directive("ripple", ripple).mount("#app");
