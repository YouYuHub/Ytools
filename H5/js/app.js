"use strict";
/**
 * 应用入口：初始化
 * 模块拆分见 js/app/ 目录；加载顺序见 index.html（core 最先、本文件最后）
 * 依赖：js/app/ 全部模块（经 window.App 共享）
 */
(function (App) {
    "use strict";
    const { refreshThemeUI, updateExportButton, autosize, isMobile, sidebar, sessionList, loadTools, loadWorkDir, loadSessions, openSession, startNewChat } = App;
    function init() {
        refreshThemeUI();
        updateExportButton();
        autosize();
        if (isMobile())
            sidebar.classList.add("collapsed");
        loadTools();
        loadWorkDir();
        // 全局显示名（.env USER_NAME）：首屏拉取一次，点击侧边栏名字可改
        if (App.loadUserProfile)
            App.loadUserProfile();
        if (App.loadSpeechInputSettings)
            App.loadSpeechInputSettings();
        // List loading and initial navigation are independent. A lightweight lookup
        // validates the target without waiting for every sidebar row to render.
        const target = new URLSearchParams(location.search).get("session");
        loadSessions();
        if (App.sessionActivity)
            App.sessionActivity.start();
        App.openInitialSession(target);
    }
    init();
})(window.App);
