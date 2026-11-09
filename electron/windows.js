/**
 * BatchSentry — 主窗口
 *
 * 从 `electron/main.js` 拆出（TODO 0-86 上帝模块拆分）：本模块只负责
 * `BrowserWindow` 的创建与安全边界（外链、同窗导航白名单、DevTools），
 * 不感知后端生命周期。
 *
 * `host` / `port` 由 `main.js` 传入 —— 常量只保留在 `main.js` 一处，
 * 避免两处各写一份后漂移。
 */

const { app, BrowserWindow, shell } = require("electron");
const path = require("path");
const fs = require("fs");

const { closeSplash } = require("./splash");

let mainWindow = null;

/**
 * Create the main application window.
 *
 * @param {{ host: string, port: number }} options
 */
function createWindow({ host, port }) {
  // Icon path — only set if file exists (avoid crash when icon.ico missing)
  const iconPath = path.join(__dirname, "icon.ico");
  const windowOptions = {
    width: 1440,
    height: 900,
    minWidth: 1024,
    minHeight: 700,
    backgroundColor: "#ffffff",
    title: "BatchSentry — GMP 批生产记录合规检查",
    show: false, // 隐藏直到内容加载完成，避免白屏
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
  };
  try {
    if (fs.existsSync(iconPath)) {
      windowOptions.icon = iconPath;
    }
  } catch {
    // ignore — electron-builder will use default icon in packaged mode
  }

  mainWindow = new BrowserWindow(windowOptions);

  // Load the app
  mainWindow.loadURL(`http://${host}:${port}/`);

  // 内容加载完成后才显示主窗口 + 销毁 splash
  mainWindow.webContents.once("did-finish-load", () => {
    closeSplash();
    mainWindow.show();
  });

  // Open external links (PDFs, links with target=_blank) in the default browser.
  // 对抗审查 P2-N：原实现对非 http(s) 协议一律 allow —— 页面里任何
  // window.open("file:///...") / target=_blank 会开新 BrowserWindow 加载
  // 本地文件（file:// 窗口可读任意本地路径）。收紧：仅 http(s) 交给系统
  // 浏览器，其余（file:/javascript:/data: 等）一律 deny。
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("http://") || url.startsWith("https://")) {
      shell.openExternal(url);
    }
    return { action: "deny" };
  });

  // Block same-window navigation away from the local server. setWindowOpenHandler
  // only covers window.open — without this guard, window.location = "https://..."
  // (or any injected <a> click) would navigate the trusted app window to an
  // attacker-controlled page (credential phishing against GMP users).
  mainWindow.webContents.on("will-navigate", (event, url) => {
    const allowedPrefixes = [
      `http://${host}:${port}/`,
      `http://localhost:${port}/`,
    ];
    if (!allowedPrefixes.some((prefix) => url.startsWith(prefix))) {
      event.preventDefault();
    }
  });

  // DevTools in dev mode only
  if (!app.isPackaged) {
    mainWindow.webContents.openDevTools({ mode: "detach" });
  }

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

/** 当前主窗口（未创建/已关闭时为 null）。 */
function getMainWindow() {
  return mainWindow;
}

module.exports = { createWindow, getMainWindow };
