// WebChat 前端 renderMd 的离线检查（由 tests/test_webchat.py 调用；无 node 时该用例跳过）。
//
// 用法：node webchat_render_md.js <app.js 路径>
//
// 从 app.js 源码里取出 escapeHtml / renderMd 两个纯函数直接执行，不加载页面。
// 存在的意义：renderMd 拼的是 HTML 字符串，漏一个闭合引号这类错误 node --check 查不出来，
// 却会让整张卡片的 DOM 结构错乱（曾实际发生过），所以对输出做逐字比对。
"use strict";

const fs = require("fs");

const src = fs.readFileSync(process.argv[2], "utf8").replace(/\r\n/g, "\n");

function grab(marker, endMarker, name) {
  const start = src.indexOf(marker);
  if (start < 0) throw new Error(`${name} 未找到`);
  const end = src.indexOf(endMarker, start + marker.length);
  if (end < 0) throw new Error(`${name} 结束位置未找到`);
  return src.slice(start, end + endMarker.length);
}

const escapeSrc = grab("const escapeHtml = ", ";\n", "escapeHtml");
const renderSrc = grab("function renderMd(text)", "\n}\n", "renderMd");
const renderMd = new Function(`${escapeSrc}\n${renderSrc}\nreturn renderMd;`)();
const badgeSrc = grab("function proactiveBadge(profile)", "\n}", "proactiveBadge");
const proactiveBadge = new Function(`${badgeSrc}\nreturn proactiveBadge;`)();

let failed = 0;
function check(cond, name, detail) {
  if (!cond) failed += 1;
  console.log(`  ${cond ? "PASS" : "FAIL"}  ${name}`);
  if (!cond && detail !== undefined) console.log(`       实际输出：${JSON.stringify(detail)}`);
}

check(proactiveBadge({ allow_proactive_msg: true }) === " · ✅ 主动消息：允许",
  "允许主动消息时显示允许徽标", proactiveBadge({ allow_proactive_msg: true }));
check(proactiveBadge({ allow_proactive_msg: false }) === " · ⚠️ 主动消息受限（被动回复窗口外发不出）",
  "受限时保留警告徽标", proactiveBadge({ allow_proactive_msg: false }));
check(proactiveBadge({ allow_proactive_msg: null }) === "",
  "权限未知时不显示误导徽标", proactiveBadge({ allow_proactive_msg: null }));

const card = "**✅ 构建完成**\n\n耗时 3m\n\n> 分支：main\n> 提交：abc1234\n\n*zcode · 11-21 09:36*";
const out = renderMd(card);
check(out === '<div class="md-body"><div><strong>✅ 构建完成</strong></div>'
  + '<div class="md-gap">耗时 3m</div><div class="md-quote md-gap">分支：main</div>'
  + '<div class="md-quote">提交：abc1234</div><div class="md-gap"><em>zcode · 11-21 09:36</em></div></div>',
  "网关 MD 卡片逐字还原（标题/段距/引用/页脚）", out);

check(!/ class="[^"]*>/.test(out), "class 属性引号闭合（无残缺属性）", out);
check(!/class=""/.test(out) && !/class=" / .test(out), "无空 class 与前导空格", out);

const rich = renderMd("## 标题\n- **一** 与 `code`\n* 二 ~~删~~");
check(rich.includes('<div class="md-h">标题</div>')
  && rich.includes('<div class="md-li">\u2022 <strong>一</strong> 与 <code>code</code></div>')
  && rich.includes('<div class="md-li">\u2022 二 <del>删</del></div>'),
  "标题/列表/加粗/代码/删除线", rich);

const evil = renderMd('> <script>window.__xss=1</script> <img src=x onerror="alert(1)"> "引号" & \'单引号\'');
check(!/<script|<img/i.test(evil), "HTML 标签被转义（不能注入 script/img）", evil);
check(evil.includes("&lt;script&gt;") && evil.includes("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"),
  "尖括号与双引号转义为实体", evil);
check(evil.includes("&amp; &#39;单引号&#39;"), "& 与单引号转义为实体", evil);

check(renderMd("") === '<div class="md-body"></div>' && renderMd(null) === '<div class="md-body"></div>',
  "空输入 / null 不抛异常");
check(renderMd("a*b 2*3 **c**") === '<div class="md-body"><div>a*b 2*3 <strong>c</strong></div></div>',
  "孤立的星号（乘号等）不被当成斜体", renderMd("a*b 2*3 **c**"));

process.exit(failed ? 1 : 0);
