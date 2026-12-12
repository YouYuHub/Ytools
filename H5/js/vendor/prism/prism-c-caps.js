/**
 * Prism c/cpp 扩展：全大写单词（宏/枚举常量，如 MAX_SIZE/NULL/EOF）→ caps-constant（紫）。
 * 与 Python 口径一致：2 字符起算，单字符 A/B/C 不算；颜色见 _prism.scss 的 --prism-caps。
 * 在 prism-cpp.min.js 之后加载；c 与 cpp 需分别注入（cpp 是 extend 克隆，改 c 不影响 cpp）。
 *
 * 键序说明（Prism 源码行为）：
 * - 插到 keyword 之前：comment/string/macro/class-name 在其之前，裸标识符才轮到这里；
 * - C 自带的 constant 固定名单（NULL/EOF…）在 keyword 之后，caps 先命中 → 统一紫色；
 * - #define 整行被 macro 贪婪规则先吃掉，定义行保持原色，仅使用处变紫（符合预期）。
 */
(function (Prism) {
  if (!Prism || !Prism.languages) return;
  var CAPS = {
    "caps-constant": {
      pattern: /\b[A-Z][A-Z0-9_]+\b/,
      alias: "constant"
    }
  };
  if (Prism.languages.c) {
    Prism.languages.insertBefore("c", "keyword", CAPS);
  }
  if (Prism.languages.cpp) {
    Prism.languages.insertBefore("cpp", "keyword", CAPS);
  }
})(window.Prism);
