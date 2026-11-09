/**
 * BatchSentry — splash（首屏反馈窗口）
 *
 * 从 `electron/main.js` 拆出（TODO 0-86 上帝模块拆分）：本模块只负责 splash
 * 窗口**本身** —— 创建、更新状态文案、关闭。它不感知后端生命周期：谁在等待、
 * 等到哪一步，全部由 `main.js` 决定并调用 `setSplashStatus()`。
 *
 * 为什么用 data: URL：dev 与打包两种形态都不需要额外的 `splash.html` 文件。
 */

const { BrowserWindow } = require("electron");

let splashWindow = null;

/**
 * Create the splash window shown while the Python server boots.
 *
 * Minimal HTML, no external deps. Phase 8: status text updated in real time.
 */
function createSplashWindow() {
  splashWindow = new BrowserWindow({
    width: 480,
    height: 320,
    frame: false,
    resizable: false,
    minimizable: false,
    maximizable: false,
    center: true,
    show: true,
    backgroundColor: "#ffffff",
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      // R78 第十八批：Electron 官方安全清单第 4 项「Enable process sandboxing」。
      // Electron ≥20 默认即 true —— 这里**显式**写出，使"沙箱开着"成为
      // 机检锁定的不变式，防未来改动静默关掉（`nodeIntegration: true` 会
      // 连带关闭沙箱，而 `sandbox: false` 是静默的）。渲染层是纯网页、
      // 不使用任何 Electron API（无 preload / contextBridge），故零行为变更。
      sandbox: true,
    },
  });

  // Inline splash HTML — minimalist BatchSentry branding + spinner + status
  splashWindow.loadURL(
    "data:text/html;charset=utf-8," +
      encodeURIComponent(`<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
      "Microsoft YaHei", "微软雅黑", system-ui, sans-serif;
    background: #ffffff;
    color: #0a0a0a;
    height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 24px;
    user-select: none;
    -webkit-app-region: no-drag;
  }
  h1 {
    font-size: 22px;
    font-weight: 600;
    letter-spacing: -0.02em;
  }
  .spinner {
    /* 2026-08/2026-08-20: 旋转 spinner 在软件渲染（无 GPU 的 VM/远程桌
       面，帧率 16-40fps）下，无论 steps(8) 离散步进还是线性旋转，都会
       出现明显的"顿挫/跳帧"观感（每帧跳过 >1 步）。改为无位移的呼吸
       光点：仅有 opacity 变化，低帧下视觉连续，不再有位置跳变。 */
    display: flex;
    gap: 6px;
    align-items: center;
  }
  .spinner i {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #0a0a0a;
    opacity: 0.25;
    animation: breath 1.0s ease-in-out infinite;
  }
  .spinner i:nth-child(2) { animation-delay: 0.2s; }
  .spinner i:nth-child(3) { animation-delay: 0.4s; }
  @keyframes breath {
    0%, 100% { opacity: 0.25; transform: scale(1); }
    50% { opacity: 1; transform: scale(1.25); }
  }
  #status {
    font-size: 13px;
    color: #71717a;
    font-weight: 400;
    text-align: center;
    min-height: 18px;
  }
</style>
</head>
<body>
  <h1 id="brand"></h1>
  <div class="spinner"><i></i><i></i><i></i></div>
  <p id="status"></p>
  <script>
    // 对抗审查（分发实证 #1）：首帧曾直接渲染中文文本，软件渲染环境下
    // DirectWrite 的 CJK 回退字体（雅黑）尚未就绪 → 先画出方框（tofu），
    // 数秒后字体可用才恢复正常 —— 观感即"先方框、后动画/文字"。
    // 修复：spinner 圆点是纯形状不依赖字形，立即呈现；文本等 fonts.ready
    // （300ms 兜底）再填充，首帧永远是干净的 白底+呼吸点。
    (function () {
      var fill = function () {
        document.getElementById("brand").textContent = "BatchSentry";
        document.getElementById("status").textContent = "正在初始化…";
      };
      if (document.fonts && document.fonts.ready) {
        var done = false;
        var go = function () { if (!done) { done = true; fill(); } };
        document.fonts.ready.then(go);
        setTimeout(go, 300);
      } else {
        fill();
      }
    })();
  </script>
</body>
</html>`),
  );

  splashWindow.on("closed", () => {
    splashWindow = null;
  });
}

/**
 * Update splash status text (Phase 8).
 * Safe to call before splashWindow exists or after it's destroyed.
 */
function setSplashStatus(text) {
  if (!splashWindow || splashWindow.isDestroyed()) return;
  try {
    splashWindow.webContents.executeJavaScript(
      `document.getElementById('status').textContent = ${JSON.stringify(text)};`,
      true,
    );
  } catch {
    // splash may be mid-load; ignore
  }
}

/**
 * Close the splash window. Idempotent — safe to call when it's already gone.
 */
function closeSplash() {
  if (splashWindow && !splashWindow.isDestroyed()) {
    splashWindow.close();
  }
  splashWindow = null;
}

module.exports = { createSplashWindow, setSplashStatus, closeSplash };
