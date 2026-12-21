/* 前端进度逻辑回归测试（node 直接跑，不需要浏览器）
 *
 * 覆盖两个真实缺陷：
 *   1. 多张下载结束后右下角停在倒数第二张（旧版显示 "3 / 4"）
 *   2. 多张下载没有字节进度与速度（只有张数）
 *
 * 用法：node tests/ui_progress.test.js
 */

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const APP_JS = path.join(__dirname, "..", "ui", "app.js");

/* ---------------- 极简 DOM ---------------- */

const registry = new Map();

function makeClassList(classes) {
  return {
    add: (c) => classes.add(c),
    remove: (c) => classes.delete(c),
    contains: (c) => classes.has(c),
    toggle: (c) => (classes.has(c) ? classes.delete(c) : classes.add(c))
  };
}

function makeEl(id) {
  const classes = new Set();
  const el = {
    id,
    tagName: "DIV",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    style: {},
    children: [],
    scrollTop: 0,
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      return child;
    },
    setAttribute() {},
    getAttribute() {
      return null;
    },
    addEventListener() {},
    removeEventListener() {},
    querySelector() {
      return makeEl(id + "-q");
    },
    querySelectorAll() {
      return [];
    },
    focus() {},
    blur() {}
  };
  Object.defineProperty(el, "className", {
    get() {
      return Array.from(classes).join(" ");
    },
    set(v) {
      classes.clear();
      String(v || "")
        .split(/\s+/)
        .filter(Boolean)
        .forEach((c) => classes.add(c));
    }
  });
  el.classList = makeClassList(classes);
  return el;
}

function byId(id) {
  if (!registry.has(id)) {
    registry.set(id, makeEl(id));
  }
  return registry.get(id);
}

/* ---------------- 假时钟（让速度计算可控） ---------------- */

let fakeNow = 1700000000000;
class FakeDate extends Date {
  static now() {
    return fakeNow;
  }
}
const advance = (ms) => {
  fakeNow += ms;
};

/* ---------------- 运行环境 ---------------- */

const documentStub = {
  getElementById: byId,
  createElement: (tag) => makeEl("new-" + tag),
  createDocumentFragment: () => makeEl("fragment"),
  addEventListener() {},
  body: makeEl("body")
};

const windowStub = {
  // 注册 DOMContentLoaded 时立刻执行 init，让 dom 缓存被填充
  addEventListener(type, handler) {
    if (type === "DOMContentLoaded" && typeof handler === "function") {
      handler();
    }
  },
  removeEventListener() {},
  setInterval: () => 1,
  clearInterval() {},
  setTimeout: () => 1,
  clearTimeout() {},
  pywebview: null,
  document: documentStub
};

const sandbox = {
  window: windowStub,
  document: documentStub,
  Date: FakeDate,
  console,
  Object,
  Array,
  Math,
  JSON,
  Number,
  String,
  Set,
  Promise
};
sandbox.globalThis = sandbox;
sandbox.window.document = documentStub;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(APP_JS, "utf8"), sandbox, { filename: "app.js" });

// 触发 init（DOMContentLoaded）
const app = sandbox.window.__xhs;
if (!app) {
  console.error("FAIL: app.js 没有挂载 window.__xhs");
  process.exit(1);
}

/* ---------------- 断言工具 ---------------- */

let passed = 0;
const failures = [];

function check(name, fn) {
  try {
    fn();
    passed += 1;
    console.log("  ok   " + name);
  } catch (err) {
    failures.push(name + " → " + err.message);
    console.log("  FAIL " + name + " → " + err.message);
  }
}

function assertEq(actual, expected, label) {
  if (actual !== expected) {
    throw new Error((label || "") + " 期望 [" + expected + "] 实际 [" + actual + "]");
  }
}

function assertMatch(actual, re, label) {
  if (!re.test(actual)) {
    throw new Error((label || "") + " 不匹配 " + re + "，实际 [" + actual + "]");
  }
}

const progressText = () => byId("progressText").textContent;
const barWidth = () => byId("progressBar").style.width;
const barDone = () => byId("progressBar").classList.contains("done");

/* ---------------- 用例 ---------------- */

console.log("\n[多张下载] 4 张，每张约 1.9MB");

const NAMES = ["a_001.png", "a_002.png", "a_003.png", "a_004.png"];
const SIZES = [1980000, 1950000, 2010000, 1880000];

app.downloadStarted(4);
check("开始时显示 0 / 4 张", () => {
  assertEq(progressText(), "0 / 4 张");
  assertEq(barWidth(), "0%");
});

// 第 1 张开始接收，先只有它拿到 Content-Length
advance(300);
app.updateBytes(400000, SIZES[0], NAMES[0]);
advance(300);
app.updateBytes(900000, SIZES[0], NAMES[0]);
app.updateBytes(380000, SIZES[1], SIZES[1]);
app.updateBytes(300000, SIZES[2], SIZES[2]);
check("按字节显示 MB / MB（百分比）", () => {
  assertMatch(progressText(), /^\d+\.\d+ MB \/ \d+\.\d+ MB（\d+%）/);
});

check("显示下载速度", () => {
  assertMatch(progressText(), /\d+(\.\d+)? (KB|MB)\/s/);
});

check("显示张数", () => {
  assertMatch(progressText(), /0 \/ 4 张$/);
});

check("速度不为零且合理", () => {
  const m = progressText().match(/([\d.]+) (KB|MB)\/s/);
  const value = parseFloat(m[1]);
  if (value <= 0) throw new Error("速度为 0");
});

// 三张陆续完成（完成前把该张的最终字节数报满，和真实流式读取一致）
advance(300);
app.updateBytes(SIZES[0], SIZES[0], NAMES[0]);
app.updateProgress(1, 4, NAMES[0]);
advance(300);
app.updateBytes(SIZES[1], SIZES[1], NAMES[1]);
app.updateProgress(2, 4, NAMES[1]);
advance(300);
app.updateBytes(SIZES[2], SIZES[2], NAMES[2]);
app.updateProgress(3, 4, NAMES[2]);

check("第 3 张完成时显示 3 / 4 张", () => {
  assertMatch(progressText(), /3 \/ 4 张$/);
});

// ★ 关键回归点：最后一张完成，旧版会停在 3 / 4
advance(300);
app.updateBytes(SIZES[3], SIZES[3], NAMES[3]);
app.updateProgress(4, 4, NAMES[3]);

check("最后一张完成：张数必须到 4 / 4", () => {
  assertMatch(progressText(), /4 \/ 4 张$/);
});

check("最后一张完成：进度条 100% 且为完成态", () => {
  assertEq(barWidth(), "100%");
  if (!barDone()) throw new Error("进度条没有加 done 类");
});

check("最后一张完成：速度不再显示（已无传输）", () => {
  if (/\/(s|S)/.test(progressText())) {
    throw new Error("结束后仍在显示速度：" + progressText());
  }
});

const beforeFinish = progressText();

advance(400);
app.downloadFinished(4, 0, []);

check("结束文案包含 4 / 4 张", () => {
  assertMatch(progressText(), /4 \/ 4 张/);
});

check("结束文案包含总大小与用时", () => {
  assertMatch(progressText(), /\d+\.\d+ MB/);
  assertMatch(progressText(), /用时 [\d.]+ s/);
});

check("结束后进度条保持 100%", () => {
  assertEq(barWidth(), "100%");
});

check("结束文案不会回退到过程中的计数", () => {
  if (progressText() === beforeFinish) {
    throw new Error("结束文案没有被更新");
  }
});

console.log("   进程中文案样例：" + beforeFinish);
console.log("   结束时文案样例：" + progressText());
console.log("   状态行样例：" + byId("status").textContent);

console.log("\n[单张下载] 1 张大图，无 Content-Length");

app.downloadStarted(1);
check("单张开始：0 / 1 张", () => {
  assertEq(progressText(), "0 / 1 张");
});

advance(300);
app.updateBytes(1200000, 0, "big_001.png");
check("拿不到总大小时显示已接收字节", () => {
  assertMatch(progressText(), /已接收 1\.\d+ MB/);
});

advance(300);
app.updateBytes(3600000, 4800000, "big_001.png");
check("拿到总大小后显示百分比", () => {
  assertMatch(progressText(), /3\.\d+ MB \/ 4\.\d+ MB（7\d+%）/);
});
check("单张也显示速度", () => {
  assertMatch(progressText(), /\d+(\.\d+)? (KB|MB)\/s/);
});

advance(300);
app.updateProgress(1, 1, "big_001.png");
check("单张完成：1 / 1 张", () => {
  assertMatch(progressText(), /1 \/ 1 张/);
});
check("单张完成：进度条 100%", () => {
  assertEq(barWidth(), "100%");
});

console.log("\n[失败场景] 4 张里 1 张失败");

app.downloadStarted(4);
advance(300);
app.updateBytes(500000, 1000000, "b_001.png");
app.updateProgress(1, 4, "b_001.png");
advance(300);
app.updateProgress(2, 4, "b_002.png");
advance(300);
app.updateProgress(3, 4, "b_003.png");
advance(300);
app.updateProgress(4, 4, "b_004.png");
advance(300);
app.downloadFinished(3, 1, [{ name: "b_004.png", error: "403" }]);

check("有失败时仍显示 4 / 4 张", () => {
  assertMatch(progressText(), /4 \/ 4 张/);
});

/* ---------------- 汇总 ---------------- */

console.log("\n" + "=".repeat(48));
console.log(`通过 ${passed} 项，失败 ${failures.length} 项`);
if (failures.length) {
  failures.forEach((f) => console.log("  - " + f));
  process.exit(1);
}
console.log("全部通过");
