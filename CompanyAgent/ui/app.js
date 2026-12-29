/* 公司本机办公 Agent 界面。
 * 不用任何框架。文件分两部分：
 *   一、纯函数（Markdown 渲染、转义、事件归并、工具动作名等），不碰 DOM，node 里可测试；
 *   二、界面（只在浏览器里运行）。
 * 安全约定：模型输出、文件内容、工具结果一律不可信。界面只在一个地方用 innerHTML：
 * 插入 renderMarkdown() 的结果，而它先转义全部 HTML，再按固定白名单加标签。
 */
(function () {
  'use strict';

  /* ================================================================
   * 一、纯函数
   * ================================================================ */

  var ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

  function escapeHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return ESC[c]; });
  }

  function unescapeHtml(s) {
    return String(s).replace(/&(amp|lt|gt|quot|#39);/g, function (m, k) {
      return { amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'" }[k];
    });
  }

  /** 只放行 http/https 链接；其余（javascript:、data:、相对路径等）返回 null。 */
  function safeUrl(raw) {
    if (typeof raw !== 'string') return null;
    var u = raw.trim();
    if (!u || u.length > 2000) return null;
    if (/[\u0000- \u007f-\u009f"'<>`\\]/.test(u)) return null;
    if (!/^https?:\/\/[^\/?#]+/i.test(u)) return null;
    return u;
  }

  /** 去掉模型的思考段落（<think>…</think>），未闭合时把后面全部隐去。 */
  function stripThink(text) {
    var s = String(text == null ? '' : text);
    s = s.replace(/<think>[\s\S]*?<\/think>\s*/gi, '');
    var i = s.search(/<think>/i);
    if (i >= 0) s = s.slice(0, i);
    return s;
  }

  var PH = '\u0000';

  /** 行内 Markdown：行内代码、链接、自动链接、加粗、斜体、删除线。输入是原始文字，输出是安全 HTML。 */
  function renderInline(text) {
    var slots = [];
    function keep(html) { slots.push(html); return PH + (slots.length - 1) + PH; }
    var s = String(text == null ? '' : text).replace(/\u0000/g, '');

    // 1. 行内代码：原样显示
    s = s.replace(/`([^`\n]+)`/g, function (m, code) {
      return keep('<code>' + escapeHtml(code) + '</code>');
    });
    // 2. [文字](链接)
    s = s.replace(/\[([^\]\n]{1,500})\]\(([^)\s]{1,2000})(?:\s+"[^"\n]*")?\)/g, function (m, label, url) {
      var inner = emphasis(escapeHtml(label));
      var ok = safeUrl(url);
      if (!ok) return keep('<span class="md-badlink">' + inner + '</span>');
      return keep('<a href="' + escapeHtml(ok) + '" target="_blank" rel="noopener noreferrer">' + inner + '</a>');
    });
    // 3. 裸露的网址
    s = s.replace(/https?:\/\/[^\s\u0000<>"'`）)，。、；！？\]]+/gi, function (m) {
      var tail = '';
      while (/[.,;:!?]$/.test(m)) { tail = m.slice(-1) + tail; m = m.slice(0, -1); }
      var ok = safeUrl(m);
      if (!ok) return m + tail;
      return keep('<a href="' + escapeHtml(ok) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(m) + '</a>') + tail;
    });
    // 4. 其余文字一律转义，再加强调标签
    s = emphasis(escapeHtml(s));
    // 5. 放回占位内容（链接文字里可能套着行内代码，最多展开三层）
    for (var k = 0; k < 3 && s.indexOf(PH) >= 0; k++) {
      s = s.replace(/\u0000(\d+)\u0000/g, function (m, i) { return slots[+i] == null ? '' : slots[+i]; });
    }
    return s.replace(/\u0000/g, '');
  }

  /** 在已经转义过的文字上加强调标签。只插入固定标签，不引入任何属性。 */
  function emphasis(escaped) {
    return escaped
      .replace(/\*\*([^*\n]+?)\*\*/g, '<strong>$1</strong>')
      .replace(/__([^_\n]+?)__/g, '<strong>$1</strong>')
      .replace(/~~([^~\n]+?)~~/g, '<del>$1</del>')
      .replace(/(^|[^*\w])\*([^*\s][^*\n]*?)\*(?!\*)/g, '$1<em>$2</em>');
  }

  var RE_FENCE = /^\s{0,3}(`{3,}|~{3,})\s*([^\s`]*)/;
  var RE_HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
  var RE_HR = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
  var RE_LIST = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  var RE_QUOTE = /^\s{0,3}>\s?(.*)$/;
  var RE_TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

  function splitRow(line) {
    var s = line.trim();
    if (s.charAt(0) === '|') s = s.slice(1);
    if (s.charAt(s.length - 1) === '|' && s.charAt(s.length - 2) !== '\\') s = s.slice(0, -1);
    var cells = [], cur = '';
    for (var i = 0; i < s.length; i++) {
      var c = s.charAt(i);
      if (c === '\\' && s.charAt(i + 1) === '|') { cur += '|'; i++; continue; }
      if (c === '|') { cells.push(cur.trim()); cur = ''; continue; }
      cur += c;
    }
    cells.push(cur.trim());
    return cells;
  }

  function isTableStart(lines, i) {
    return lines[i].indexOf('|') >= 0 && i + 1 < lines.length && RE_TABLE_SEP.test(lines[i + 1]) &&
      lines[i + 1].indexOf('-') >= 0;
  }

  function isBlockStart(lines, i) {
    var l = lines[i];
    return RE_FENCE.test(l) || RE_HEADING.test(l) || RE_HR.test(l) || RE_LIST.test(l) || RE_QUOTE.test(l) ||
      isTableStart(lines, i);
  }

  function indentOf(s) {
    var n = 0;
    for (var i = 0; i < s.length; i++) {
      if (s.charAt(i) === ' ') n += 1; else if (s.charAt(i) === '\t') n += 4; else break;
    }
    return n;
  }

  function buildList(tokens, pos) {
    var base = tokens[pos].indent;
    var ordered = tokens[pos].ordered;
    var open = ordered ? '<ol' + (tokens[pos].start > 1 ? ' start="' + tokens[pos].start + '"' : '') + '>' : '<ul>';
    var html = open;
    while (pos < tokens.length && tokens[pos].indent >= base) {
      var t = tokens[pos];
      if (t.indent === base && t.ordered !== ordered) break;   // 有序和无序换了，另起一个列表
      if (t.indent > base && /<\/li>$/.test(html)) {
        var r = buildList(tokens, pos);
        html = html.replace(/<\/li>$/, r.html + '</li>');
        pos = r.pos;
        continue;
      }
      var body = t.text, check = '';
      var m = /^\[([ xX])\]\s+(.*)$/.exec(body);
      if (m) { check = '<span class="md-check">' + (m[1] === ' ' ? '[ ]' : '[x]') + '</span> '; body = m[2]; }
      html += '<li>' + check + body.split('\n').map(renderInline).join('<br>') + '</li>';
      pos++;
    }
    return { html: html + (ordered ? '</ol>' : '</ul>'), pos: pos };
  }

  /** 块级 Markdown。depth 用于限制引用的嵌套层数。 */
  function renderMarkdown(src, depth) {
    depth = depth || 0;
    var text = stripThink(String(src == null ? '' : src)).replace(/\r\n?/g, '\n').replace(/\u0000/g, '');
    var lines = text.split('\n');
    var out = [];
    var i = 0;
    while (i < lines.length) {
      var line = lines[i];
      var m;
      if (!line.trim()) { i++; continue; }

      if ((m = RE_FENCE.exec(line))) {
        var fence = m[1], body = [];
        i++;
        var closeRe = new RegExp('^\\s{0,3}' + (fence.charAt(0) === '`' ? '`' : '~') + '{' + fence.length + ',}\\s*$');
        while (i < lines.length && !closeRe.test(lines[i])) { body.push(lines[i]); i++; }
        i++; // 跳过结尾的围栏（没有也无妨）
        out.push('<pre class="md-code"><code>' + escapeHtml(body.join('\n')) + '</code></pre>');
        continue;
      }
      if ((m = RE_HEADING.exec(line))) {
        var lv = m[1].length;
        out.push('<h' + lv + '>' + renderInline(m[2]) + '</h' + lv + '>');
        i++; continue;
      }
      if (RE_HR.test(line)) { out.push('<hr>'); i++; continue; }

      if (isTableStart(lines, i)) {
        var head = splitRow(lines[i]);
        var aligns = splitRow(lines[i + 1]).map(function (c) {
          var l = c.charAt(0) === ':', r = c.charAt(c.length - 1) === ':';
          return l && r ? 'center' : r ? 'right' : '';
        });
        var html = '<div class="md-table"><table><thead><tr>';
        head.forEach(function (c, k) {
          html += '<th' + (aligns[k] ? ' class="al-' + aligns[k] + '"' : '') + '>' + renderInline(c) + '</th>';
        });
        html += '</tr></thead><tbody>';
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0) {
          var cells = splitRow(lines[i]);
          html += '<tr>';
          for (var k = 0; k < head.length; k++) {
            html += '<td' + (aligns[k] ? ' class="al-' + aligns[k] + '"' : '') + '>' + renderInline(cells[k] || '') + '</td>';
          }
          html += '</tr>';
          i++;
        }
        out.push(html + '</tbody></table></div>');
        continue;
      }

      if (RE_QUOTE.test(line)) {
        var q = [];
        while (i < lines.length && (m = RE_QUOTE.exec(lines[i]))) { q.push(m[1]); i++; }
        out.push('<blockquote>' + (depth < 3 ? renderMarkdown(q.join('\n'), depth + 1)
          : '<p>' + q.map(renderInline).join('<br>') + '</p>') + '</blockquote>');
        continue;
      }

      if (RE_LIST.test(line)) {
        var tokens = [];
        while (i < lines.length) {
          var l = lines[i];
          var lm = RE_LIST.exec(l);
          if (lm) {
            tokens.push({ indent: indentOf(lm[1]), ordered: /\d/.test(lm[2]), start: parseInt(lm[2], 10) || 1, text: lm[3] });
            i++; continue;
          }
          if (l.trim() && tokens.length && indentOf(l) >= 2 && !RE_FENCE.test(l)) {
            tokens[tokens.length - 1].text += '\n' + l.trim();
            i++; continue;
          }
          // 列表项之间的单个空行：后面还是列表就继续
          if (!l.trim() && i + 1 < lines.length && RE_LIST.test(lines[i + 1])) { i++; continue; }
          break;
        }
        // 同一层第一个缩进作为基准，避免第一项就缩进时出错
        var minIndent = Math.min.apply(null, tokens.map(function (t) { return t.indent; }));
        tokens.forEach(function (t) { t.indent -= minIndent; });
        var pos = 0;
        while (pos < tokens.length) {
          var r = buildList(tokens, pos);
          out.push(r.html);
          pos = r.pos;
        }
        continue;
      }

      var para = [];
      while (i < lines.length && lines[i].trim() && (para.length === 0 || !isBlockStart(lines, i))) {
        para.push(lines[i]); i++;
      }
      out.push('<p>' + para.map(function (p) { return renderInline(p.trim()); }).join('<br>') + '</p>');
    }
    return out.join('\n');
  }

  /* ---------------- 工具动作名 ---------------- */

  var RISK_LABEL = {
    none: '无风险', read: '只读', create: '新建', overwrite: '覆盖', delete: '删除',
    exec: '执行代码', external: '对外', memory: '记忆', skill: '技能', web: '网页操作', submit: '提交',
    read_outside: '读文件夹外的文件', own_submit: '在你的 Chrome 里提交', original: '改你原有的文件',
    native_input: '操作当前桌面控件', pay: '付款、转账',
    write_outside: '存到文件夹外面'
  };

  function str(v) {
    if (v == null) return '';
    if (typeof v === 'string') return v;
    try { return JSON.stringify(v); } catch (e) { return String(v); }
  }

  function clip(s, n) {
    s = str(s).replace(/\s+/g, ' ').trim();
    n = n || 80;
    return s.length > n ? s.slice(0, n - 1) + '…' : s;
  }

  function firstLine(s) {
    var lines = str(s).split('\n');
    for (var i = 0; i < lines.length; i++) {
      var t = lines[i].trim();
      if (t && t.charAt(0) !== '#' && !/^(import|from)\s/.test(t)) return t;
    }
    return lines[0] || '';
  }

  function quoted(s) { s = clip(s, 60); return s ? '“' + s + '”' : ''; }
  function pathOf(a) { return str(a.path); }

  // 名字 → [平常的动作名, 取对象的函数, 覆盖时的动作名]
  /** GET /api/toolsets 的缓存（组的中文名）。纯函数里只读它；没有时用 TOOLSET_NAMES。 */
  var TOOLSET_CACHE = { list: null };

  var TOOLS = {
    list_dir: ['查看文件夹', function (a) { var p = str(a.path).trim(); return !p || p === '.' || p === './' ? '整个文件夹' : p; }],
    read_file: ['读取文件', pathOf],
    create_folder: ['新建文件夹', pathOf],
    write_file: ['写入文件', pathOf, '覆盖文件', '新建文件'],
    edit_file: ['修改文件', pathOf],
    search_files: ['搜索文件', function (a) { return quoted(a.query) + (a.glob ? '（' + str(a.glob) + '）' : ''); }],
    move_file: ['移动文件', function (a) { return str(a.src) + ' → ' + str(a.dst); }],
    save_copy: ['另存一份', function (a) { return str(a.path) + ' → ' + str(a.to); }],
    delete_file: ['删除文件', pathOf],
    excel_inspect: ['查看表格结构', pathOf],
    excel_read: ['读取表格', function (a) { return str(a.path) + (a.sheet ? ' / ' + str(a.sheet) : ''); }],
    excel_diff: ['对账两张表', function (a) { return str(a.path_a) + ' 与 ' + str(a.path_b); }, '对账并覆盖结果表'],
    write_xlsx: ['生成 Excel', pathOf, '覆盖 Excel'],
    write_docx: ['生成 Word 文档', pathOf, '覆盖 Word 文档'],
    write_pptx: ['生成 PPT', pathOf, '覆盖 PPT'],
    kb_add: ['导入资料库', pathOf],
    kb_search: ['在资料里找', function (a) { return quoted(a.query) + (a.library ? '（' + str(a.library) + '）' : ''); }],
    kb_open: ['打开资料', function (a) { return /^\d+$/.test(str(a.ref)) ? '出处 [' + str(a.ref) + ']' : str(a.ref); }],
    kb_list: ['看资料库里有什么', function (a) { return [str(a.library), a.query ? quoted(a.query) : ''].filter(Boolean).join(' '); }],
    pptx_outline: ['看 PPT 的结构', pathOf],
    document_render: ['预览文档版式', pathOf],
    document_convert: ['转换文档格式', function (a) { return str(a.path) + ' → ' + str(a.output_path); }],
    document_recalculate: ['重算工作簿公式', function (a) { return str(a.path) + ' → ' + str(a.output_path); }],
    run_code: ['组合调用工具', function () { return '按步骤核实权限'; }],
    run_python: ['运行分析代码', function (a) { return clip(firstLine(a.code), 60); }],
    // 版本 29：web_fetch 只取文字、不开网页，叫"读网页"，和"在浏览器里打开"分开
    web_fetch: ['读网页', function (a) { return str(a.url) + (a.find ? '，找' + quoted(a.find) : (Number(a.part) > 1 ? '，第 ' + Number(a.part) + ' 段' : '')); }],
    web_search: ['联网搜索', function (a) { return quoted(a.query); }],
    todo_write: ['更新计划', function (a) { return Array.isArray(a.items) ? a.items.length + ' 项' : ''; }],
    ask_user: ['向你提问', function (a) { return clip(a.question, 60); }],
    memory_save: ['记住一件事', function (a) { return quoted(a.text); }],
    memory: ['更新记忆', function (a) {
      var how = { add: '记下', replace: '改成', remove: '删掉' }[a.action] || '';
      var what = a.action === 'remove' ? a.old_text : (a.content || a.old_text);
      return what ? (how ? how + ' ' : '') + quoted(what) : '';
    }],
    session_search: ['查找以前的对话', function (a) { return a.query ? quoted(a.query) : a.session_id ? '对话 ' + str(a.session_id) : ''; }],
    skill_save: ['保存技能', function (a) { return str(a.name); }],
    // 安装别人写的技能包：没填 skills 时只是看看里面有哪些（见 toolInfo）
    skill_install: ['安装技能', function (a) { return str(a.source); }],
    skill_search: ['找技能', function (a) { return quoted(a.query); }],
    restore_file: ['恢复旧版本', function (a) { return str(a.path); }],
    github_search: ['搜 GitHub', function (a) { return quoted(a.query); }],
    schedule_create: ['创建定时任务', function (a) { return str(a.when); }],
    skill_load: ['读取技能说明', function (a) { return str(a.name); }],
    system_info: ['查看电脑配置', function () { return ''; }],
    // 版本 26：tasks 里写了几件事就是同时派几个助手
    spawn_agent: ['派助手去调查', function (a) {
      var ts = Array.isArray(a.tasks) ? a.tasks.filter(function (t) { return str(t).trim(); }) : [];
      return ts.length > 1 ? ts.length + ' 个助手同时做' : clip(a.task || ts[0], 60);
    }],
    // 第 3.4 节：按需加载工具。步骤行写成"加载工具：操作网页"（名字整句放在 verb 里，见 toolInfo）
    tool_load: ['加载工具', function () { return ''; }],
    // 操作网页、操作桌面：后端会给 display（见 displayOf），这几项只在没有 display 时（以及设置页的动作表）用
    browser_open: ['在浏览器里打开', function (a) { return str(a.url); }],
    browser_look: ['看网页', function (a) { return a.find ? quoted(a.find) : ''; }],
    browser_do: ['操作网页', function (a) { return [str(a.action), a.ref ? str(a.ref) : '', a.text ? quoted(a.text) : ''].filter(Boolean).join(' '); }],
    desktop_open: ['打开桌面程序', function (a) { return str(a.app); }],
    desktop_look: ['看桌面程序', function () { return ''; }],
    desktop_word: ['操作 Word', function (a) { return str(a.path); }],
    desktop_excel: ['操作 Excel', function (a) { return [str(a.path), str(a.sheet), str(a.address)].filter(Boolean).join(' '); }],
    desktop_do: ['操作桌面程序', function (a) { return [str(a.action), str(a.target), a.text ? quoted(a.text) : ''].filter(Boolean).join(' '); }]
  };

  /** 工具调用 → 人话。返回 {verb, target, hidden}。 */
  function toolInfo(name, args, risk) {
    var a = parseArgs(args);
    name = str(name);
    var t = TOOLS[name];
    if (t) {
      var verb = t[0];
      if ((risk === 'overwrite' || risk === 'original') && t[2]) verb = t[2];
      else if (risk === 'create' && t[3]) verb = t[3];
      var target = '';
      try { target = t[1](a); } catch (e) { target = ''; }
      if (name === 'tool_load') {
        var gs = Array.isArray(a.groups) ? a.groups : a.group != null ? [a.group] : [];
        var gn = gs.map(function (g) { return toolsetName(g, TOOLSET_CACHE.list); }).filter(Boolean).join('、');
        return { verb: gn ? '加载工具：' + gn : '加载工具', target: '', hidden: false };
      }
      if (name === 'skill_install' && !skillNames(a.skills).length) verb = '看看有哪些技能';
      return { verb: verb, target: clip(target, 120), hidden: name === 'todo_write' || name === 'ask_user' };
    }
    var mm = /^mcp_(.+)$/.exec(name);
    if (mm) {
      return { verb: '调用外部系统', target: mm[1].replace(/_/g, ' '), hidden: false };
    }
    return { verb: '使用工具', target: name, hidden: false };
  }

  /** skill_install 的 skills 参数 → 名字数组（模型有时给字符串）。 */
  function skillNames(v) {
    if (typeof v === 'string') v = v.split(/[,，、\s]+/);
    return (Array.isArray(v) ? v : []).map(function (x) { return str(x).trim(); }).filter(Boolean);
  }

  /** 安装技能的批准卡片要的东西（事件里的 display，kind 是 skill_install）→ {title, source, step, items, notes}；不是就 null。
   *  items 每项 {name, description, verdict: ok | warn | block | '', stateText, findings: [{level, text}], installable}。 */
  function skillInstallOf(x) {
    if (!x || typeof x !== 'object' || Array.isArray(x) || x.kind !== 'skill_install') return null;
    var items = (Array.isArray(x.items) ? x.items : []).filter(function (it) { return it && typeof it === 'object' && it.name; }).map(function (it) {
      var verdict = it.verdict === 'block' || it.verdict === 'warn' || it.verdict === 'ok' ? it.verdict : '';
      return { name: str(it.name), description: clip(it.description, 200), verdict: verdict, stateText: str(it.state_text),
               installable: it.installable !== false && verdict !== 'block',
               findings: (Array.isArray(it.findings) ? it.findings : []).filter(function (f) { return f && f.text; }).map(function (f) {
                 return { level: f.level === 'block' || f.level === 'warn' ? f.level : 'info', text: str(f.text) };
               }) };
    });
    return { title: clip(x.title, 120) || '安装技能', source: str(x.source), step: x.step === 'list' ? 'list' : 'install', items: items,
             notes: (Array.isArray(x.notes) ? x.notes : []).map(str).filter(Boolean) };
  }

  /** 12345 → "1.2 万"：装的次数、星数。 */
  function countText(n) {
    n = Math.max(0, Math.floor(Number(n) || 0));
    if (n < 10000) return String(n);
    return String(Math.round(n / 1000) / 10) + ' 万';
  }

  /** 找技能的结果（/api/skills/inspect 在输的不是来源时返回 mode: search）→ {query, found: [{name, source, installs, installed}],
   *  repos: [{repo, description, meta}], notes}；不是就 null。别人写的名字和简介只当文字显示。 */
  function skillSearchOf(d) {
    if (!d || typeof d !== 'object' || d.mode !== 'search') return null;
    var found = (Array.isArray(d.found) ? d.found : []).filter(function (x) { return x && x.name && x.source; }).map(function (x) {
      return { name: str(x.name), source: str(x.source), installs: Math.max(0, Number(x.installs) || 0), installed: x.installed === true };
    });
    var repos = (Array.isArray(d.repos) ? d.repos : []).filter(function (x) { return x && x.repo; }).map(function (x) {
      var meta = ['★ ' + countText(x.stars)];
      if (x.language) meta.push(str(x.language));
      if (x.license) meta.push(str(x.license));
      if (x.updated) meta.push(str(x.updated).slice(0, 7) + ' 更新');
      if (x.archived) meta.push('已归档');
      return { repo: str(x.repo), description: clip(x.description, 200), meta: meta.join(' · ') };
    });
    return { query: str(d.query), found: found, repos: repos, notes: (Array.isArray(d.notes) ? d.notes : []).map(str).filter(Boolean) };
  }

  /** GET /api/versions（不带 path）→ [{path, count, last, exists}]。 */
  function versionFiles(d) {
    return (d && Array.isArray(d.files) ? d.files : []).filter(function (f) { return f && f.path; }).map(function (f) {
      return { path: str(f.path), count: Math.max(1, Number(f.count) || 1), last: Number(f.last) || 0, exists: f.exists !== false };
    });
  }

  /** GET /api/versions?path= → [{id, when, what, size}]，新的在前。 */
  function versionRows(d) {
    return (d && Array.isArray(d.versions) ? d.versions : []).filter(function (v) { return v && v.id; }).map(function (v) {
      var at = Number(v.at) || 0;
      return { id: str(v.id), when: at ? formatTime(at * 1000) : str(v.id).split('.').pop(), size: Math.max(0, Number(v.size) || 0),
               what: v.kind === 'deleted' ? '被删除前的那份' : '被覆盖前的那份' };
    });
  }

  /** /api/state 里的 endpoints → [{name, model}]（没有名字和模型名的不要）。 */
  function endpointRows(info) {
    return (info && Array.isArray(info.endpoints) ? info.endpoints : []).filter(function (e) { return e && (e.name || e.model); })
      .map(function (e) { return { name: str(e.name), model: str(e.model) }; });
  }

  /** 分出新对话之后那句提示。 */
  function forkToast(r) {
    r = r || {};
    if (r.resent) return '分出了一个新对话，正在重来。原来的对话还在。';
    return '分出了一个新对话：那句话放进输入框了，改好再发。' + (r.had_attachments ? '当时附的图片和文件要重新加。' : '') + '原来的对话还在。';
  }

  function parseArgs(x) {
    if (x && typeof x === 'object' && !Array.isArray(x)) return x;
    if (typeof x === 'string' && x.trim()) {
      try { var v = JSON.parse(x); return v && typeof v === 'object' && !Array.isArray(v) ? v : {}; } catch (e) { return {}; }
    }
    return {};
  }

  function riskLabel(r) { return RISK_LABEL[r] || (r ? String(r) : '未知'); }

  /* ---------------- 状态文字 ---------------- */

  var STATUS_TEXT = {
    idle: '未开始', running: '运行中', waiting_approval: '等你批准', waiting_input: '等你回答',
    paused: '已暂停', done: '已完成', failed: '出错', cancelled: '已取消'
  };

  function verificationText(meta) {
    var gap = meta && (meta.fileGap ? 'file' : meta.goalGap ? 'goal' : meta.verification_gap);
    return gap === 'file' ? '部分文件未核实' : gap === 'goal' ? '仍有待办或交付物未核实' : '';
  }
  function statusText(s, meta) {
    return (s === 'done' && verificationText(meta)) || STATUS_TEXT[s] || (s ? String(s) : '未开始');
  }
  function needsAttention(s) { return s === 'waiting_approval' || s === 'waiting_input' || s === 'paused'; }
  function isActive(s) { return s === 'running' || s === 'waiting_approval' || s === 'waiting_input'; }

  /* ---------------- 事件 → 任务视图（归并） ----------------
   * view 是一个普通对象；reduceEvent 会就地修改并返回它（流式输出时避免反复复制）。
   * 每个时间线条目有稳定的 key 和版本号 v，界面按 key 增量更新。
   */

  function modelWaitText(v) {
    if (!v || v.status !== 'running' || !v.reconnecting) return '';
    return v.reconnecting === 'busy' ? '模型繁忙，重试中' : '模型重连中';
  }

  function newView(session) {
    session = session || {};
    return {
      sid: session.id || null,
      batchReading: false, fileGap: false, goalGap: false, planPending: false,
      queue: [],          // 排着还没处理的消息（docs/进度和排队.md）
      turn: null,         // 正在进行的这一轮：{t0 开始, active 已经做了多少秒, runSince 这一段从什么时候开始算（没在做是 null）}
      mode: str(session.mode).toLowerCase(),   // 对话属于哪个模式；老后端没有，是 ''
      hits: {},           // 出处编号 → 命中的片段（kb_search 的 hits），整个对话里编号不变
      grounding: {},      // 回答的事件序号 → 核对数字的结果（grounding 事件）
      feedback: {},       // 回答的事件序号 → {rating, note}（feedback 事件）
      title: session.title || '',
      status: session.status || 'idle',
      reason: (session.meta && session.meta.reason) || '',
      detachedHandoff: session.meta && session.meta.handoff_detached,
      handoffEpoch: session.meta && session.meta.handoff_epoch,
      revision: session.revision || 1,
      todo: (session.meta && Array.isArray(session.meta.todo)) ? session.meta.todo : [],
      libraries: (session.meta && Array.isArray(session.meta.libraries)) ? session.meta.libraries.map(str) : [],
      docs: (session.meta && Array.isArray(session.meta.docs)) ? session.meta.docs.map(str) : [],     // 第 2.4 节：指定文件
      tags: (session.meta && Array.isArray(session.meta.tags)) ? session.meta.tags.map(str) : [],     // 按标签
      items: [],
      byCall: {},
      artifacts: {},      // 路径 → [{id, version, note, ts}]，新版本在后
      lastSeq: 0,
      steps: 0,
      endpoint: '',
      streamN: 0,
      undoneLogs: {}      // 已撤销的记忆改动编号（memory_undo 可能先于对应的 memory 事件到达）
    };
  }

  function touch(it) { it.v = (it.v || 0) + 1; return it; }

  function findStream(view) {
    for (var i = view.items.length - 1; i >= 0; i--) {
      if (view.items[i].kind === 'assistant' && view.items[i].streaming) return i;
    }
    return -1;
  }

  function dropStream(view) {
    var i = findStream(view);
    if (i >= 0) view.items.splice(i, 1);
  }

  function toolItem(view, callId, tool, args) {
    var it = callId ? view.byCall[callId] : null;
    if (!it) {
      it = { key: 'c' + (callId || ('x' + view.items.length)), kind: 'tool', callId: callId || '', tool: str(tool),
             args: parseArgs(args), rawArgs: args, state: 'planned', v: 0 };
      view.items.push(it);
      if (callId) view.byCall[callId] = it;
    }
    return it;
  }

  function findAction(view, actionId) {
    if (!actionId) return null;
    for (var i = 0; i < view.items.length; i++) {
      if (view.items[i].kind === 'tool' && view.items[i].actionId === actionId) return view.items[i];
    }
    return null;
  }

  function addArtifact(view, p, ts) {
    if (!p || !p.path) return;
    var list = view.artifacts[p.path] || (view.artifacts[p.path] = []);
    for (var i = 0; i < list.length; i++) if (list[i].id === p.id && p.id) return;
    list.push({ id: p.id || '', path: p.path, version: p.version || list.length + 1, note: p.note || '', ts: ts || 0 });
    list.sort(function (a, b) { return a.version - b.version; });
  }

  /** 这一轮开始（或接着）做了：从 ts 起计时。 */
  function turnResume(view, ts) {
    var t = view.turn;
    ts = Number(ts) || 0;
    if (!t) t = view.turn = { t0: ts, active: 0, runSince: null };
    if (t.runSince == null && ts) t.runSince = ts;
  }

  /** 这一轮停下了（做完、等你、暂停、出错）：把这一段算进去。 */
  function turnPause(view, ts) {
    var t = view.turn;
    ts = Number(ts) || 0;
    if (!t || t.runSince == null) return;
    if (ts > t.runSince) t.active += ts - t.runSince;
    t.runSince = null;
  }

  /** 排着的消息：[{id, text, files, images, skill, deep, clipped}]。没有 id 的丢掉。 */
  /** "它正在做的时候又说了一句"的三种处理：排队（默认）、插话、打断。不认识的值按排队。 */
  function busyMode(v) { return v === 'interrupt' || v === 'steer' ? v : 'queue'; }

  function normalizeQueue(list) {
    return (Array.isArray(list) ? list : []).filter(function (x) { return x && x.id; }).map(function (x) {
      return { id: str(x.id), text: str(x.text), files: normalizeFiles(x.files), images: Math.max(0, parseInt(x.images, 10) || 0),
               skill: str(x.skill), deep: x.deep === true, clipped: x.clipped === true,
               steer: x.steer === true, canSteer: x.can_steer === true };
    });
  }

  /** 排着的一条消息显示成一行字：文字的第一行；没有文字时说附了什么。 */
  function queueLine(q) {
    q = q || {};
    var t = str(q.text).replace(/\s+/g, ' ').trim();
    var extra = [];
    if (q.files && q.files.length) extra.push(q.files.length + ' 个文件');
    if (q.images) extra.push(q.images + ' 张图');
    if (q.skill) extra.push('技能：' + q.skill);
    return { text: t || (extra.length ? '（' + extra.join('，') + '）' : '（空）'), extra: t ? extra.join(' · ') : '' };
  }

  /** 输入框上面那一栏的标题。busy：这一轮还在做。 */
  function queueHead(n, status) {
    if (!n) return '';
    if (status === 'compacting') return '排着 ' + n + ' 条，上下文整理完就发';      // 版本 26
    if (status === 'paused') return '已保留 ' + n + ' 条。点上方“继续”，原任务完成后按顺序处理';
    if (status === 'running') return '排着 ' + n + ' 条，这一轮做完后按顺序处理';
    if (status === 'waiting_approval') return '排着 ' + n + ' 条，等上面那一步批准或拒绝、这一轮做完后再处理';
    if (status === 'waiting_input') return '排着 ' + n + ' 条，你回答了上面的问题、这一轮做完后再处理';
    return '上一轮没有做完，这 ' + n + ' 条还没发';
  }

  /** 排着的消息现在是不是停着（要用户点"接着发"）。 */
  function queueHeld(n, status) {
    return n > 0 && status !== 'running' && status !== 'waiting_approval' && status !== 'waiting_input' && status !== 'compacting';
  }

  function reduceEvent(view, ev) {
    if (!ev || typeof ev !== 'object') return view;
    var seq = typeof ev.seq === 'number' ? ev.seq : null;
    if (seq != null) {
      if (seq <= view.lastSeq) return view;   // 重连补发时的重复事件
      view.lastSeq = seq;
    }
    var p = ev.payload && typeof ev.payload === 'object' ? ev.payload : {};
    var key = seq != null ? 'e' + seq : 'n' + view.items.length + '_' + (ev.type || '');
    var it;
    switch (ev.type) {
      case 'user_message':
        view.reconnecting = '';
        dropStream(view);
        if (seq != null) view.turnSeq = Math.max(view.turnSeq || 0, seq);
        view.batchReading = Array.isArray(p.files) && p.files.length > 1;
        view.fileGap = false;
        view.planPending = false;
        view.goalGap = false;
        // 一句话开始新的一轮：记下这一轮用了多久（只算 Agent 在做的时间，等你批准、停下的时间不算）
        turnPause(view, ev.ts);
        view.turn = { t0: Number(ev.ts) || 0, active: 0, runSince: view.status === 'running' ? Number(ev.ts) || null : null };
        view.items.push({ key: key, kind: 'user', seq: typeof seq === 'number' ? seq : null, text: str(p.text), images: Array.isArray(p.images) ? p.images : [],
                          files: normalizeFiles(p.files), skill: p.skill ? str(p.skill) : '', deep: p.depth === 'deep', ts: ev.ts, v: 0,
                          turn: view.turn });
        if (!view.title && p.text) view.title = clip(p.text, 20);
        break;

      case 'steer':
        // 插话：它做事的过程中你说的一句，接在那一步后面递给它了。显示成你的话，不算新的一轮
        if (str(p.text).trim()) view.items.push({ key: key, kind: 'user', text: str(p.text), images: [], files: [], skill: '', deep: false,
                                                  steer: true, ts: ev.ts, v: 0, turn: view.turn });
        break;

      case 'assistant_delta': {
        // 批量附件可能还在补读。未核验的草稿不闪现成已完成的答案或待用户确认的问题。
        if (view.batchReading || view.planPending) break;
        // 片段没有序号。它带着"那次模型调用开始时账本写到第几条"（base）：如果这次调用的最终回答
        // 已经在视图里了（装载对话时先拿到了账本、缓冲里的片段后到），这些片段就是过时的，丢掉，
        // 否则同一段回答会显示两遍
        if (p.base != null && view.asstSeq != null && view.asstSeq > Number(p.base)) break;
        var si = findStream(view);
        if (si < 0) {
          view.streamN++;
          view.items.push({ key: 's' + view.streamN + '_' + view.lastSeq, kind: 'assistant', text: '', streaming: true, v: 0 });
          si = view.items.length - 1;
        }
        it = view.items[si];
        it.text += str(p.text);
        touch(it);
        break;
      }

      case 'run_continued':
        if (p.reason === 'reconnect') view.reconnecting = '';
        break;
      case 'model_retry': {
        view.reconnecting = p.reason === 'reconnect'
          ? (p.http_status === 429 || p.http_status === 503 ? 'busy' : 'network') : '';
        // 刚才的草稿不会落账。重试失败或断线时也不能把它留成一条等用户回答的问题。
        var draft = findStream(view);
        if (draft >= 0) view.items.splice(draft, 1);
        if (seq != null) view.asstSeq = seq;
        break;
      }

      case 'assistant_message': {
        view.reconnecting = '';
        var content = str(p.content);
        var idx = findStream(view);
        if (seq != null) view.asstSeq = seq;
        if (stripThink(content).trim()) {
          if (idx >= 0) {
            it = view.items[idx];
            it.text = content; it.streaming = false; it.ts = ev.ts;
            it.calls = Array.isArray(p.tool_calls) ? p.tool_calls.length : 0;
            touch(it);
          } else {
            view.items.push({ key: key, kind: 'assistant', text: content, streaming: false, ts: ev.ts, v: 0,
                              calls: Array.isArray(p.tool_calls) ? p.tool_calls.length : 0 });
            it = view.items[view.items.length - 1];
          }
          if (seq != null) it.seq = seq;        // 核对结果、反馈按这个序号挂上来
        } else if (idx >= 0) {
          view.items.splice(idx, 1);
        }
        var calls = Array.isArray(p.tool_calls) ? p.tool_calls : [];
        calls.forEach(function (tc) {
          if (!tc || typeof tc !== 'object') return;
          var t = toolItem(view, tc.id, tc.name, tc.arguments);
          if (tc.name === 'spawn_agent' && Array.isArray(p.auto_groups) && p.auto_groups.length) {
            t.groups = p.auto_groups.length;
            t.itemList = p.auto_unit === 'items';
            t.files = p.auto_groups.reduce(function (n, g) { return n + (Array.isArray(g) ? g.length : 0); }, 0);
            t.parallel = Number(p.auto_parallel) || 0;
          }
          if (tc.error) t.parseError = str(tc.error);
          touch(t);
        });
        view.steps++;
        if (p.endpoint) view.endpoint = str(p.endpoint);
        break;
      }

      case 'approval_requested':
        it = toolItem(view, p.call_id, p.tool, p.args);
        it.state = 'awaiting';
        it.actionId = p.action_id || it.actionId;
        it.risk = p.risk || it.risk;
        if (p.args) it.args = parseArgs(p.args);
        if (p.display) it.display = mergeDisplay(it.display, p.display);
        // 这一步本来不用问，是钩子要求先问的（docs/钩子.md）
        if (p.hook && typeof p.hook === 'object') it.hook = { name: str(p.hook.name), reason: str(p.hook.reason) };
        touch(it);
        break;

      case 'approval_decided':
        it = findAction(view, p.action_id);
        if (it) {
          it.state = p.allow ? 'approved' : 'denied';
          if (p.by === 'setting') { it.state = 'failed'; it.result = '工具已禁用，未执行。'; }
          if (p.by === 'stale') { it.state = 'voided'; it.result = '组合已停止，原审批已失效。'; }
          touch(it);
        }
        break;

      case 'tool_started':
        it = toolItem(view, p.call_id, p.tool, p.args);
        it.state = 'running';
        it.actionId = p.action_id || it.actionId;
        it.startedAt = ev.ts;
        if (p.display) it.display = mergeDisplay(it.display, p.display);
        touch(it);
        break;

      case 'tool_progress':
        // 分组完成时进度会落账，重连可恢复。正在执行的组数随实时事件更新。
        if (!p.call_id) break;
        it = toolItem(view, p.call_id, null, null);
        if (p.scan && it.groups && !it.itemList && STEP_LIVE[it.state]) addScanPages(it, p.scan);
        if (typeof p.text === 'string') it.progress = p.text;
        touch(it);
        break;

      case 'tool_result':
        it = toolItem(view, p.call_id, p.tool, null);
        it.progress = '';
        if (it.scanPages) delete it.scanPages;
        var text = str(p.content);
        if (p.ok) it.state = 'done';
        else if (p.code === 'unknown_result' || p.code === 'committed_unverified') it.state = 'unknown';
        else if (p.code === 'approval_rejected') it.state = 'denied';
        // not_requested（版本 39）：全放行下用户没要的删除、改原件、提交，系统没做——不是出错，按"没执行"显示
        else if (p.code === 'stale' || p.code === 'approval_changed' || p.code === 'approval_mismatch' || p.code === 'not_requested' || /^未执行/.test(text)) it.state = 'voided';
        else if (/^用户拒绝/.test(text)) it.state = 'denied';
        else if (p.state === 'unknown' || /^此动作在执行中途程序中断/.test(text)) it.state = 'unknown';
        else it.state = 'failed';
        it.unasked = p.code === 'not_requested';
        it.result = text;
        it.truncated = !!p.truncated;
        if (p.action_id) it.actionId = p.action_id;
        if (p.display) it.display = mergeDisplay(it.display, p.display);
        it.endedAt = ev.ts;
        // 资料检索：hits 收进对话的出处表（同一个编号始终指同一段原文）；这一步记下自己找到了哪几条
        if (Array.isArray(p.hits)) it.hits = collectHits(view, p.hits);
        touch(it);
        if (it.tool === 'ask_user' || /^browser_/.test(str(it.tool))) {
          var q = findQuestion(view, p.call_id, p.question_seq);
          if (q && !q.toolEnded) {
            if (q.hc) q.toolEnded = true;  // 调用编号可以复用，下一步的结果不能改写这张卡。
            var how = '';
            if (q.hc && !p.ok && text.indexOf('无法核实') >= 0) {
              if (/页面看起来还在验证|页面还停在原来那一页/.test(text)) how = 'still_blocked';
              else how = text.indexOf('任务网页已关闭') >= 0 ? 'tab_closed' : text.indexOf('重启') >= 0 ? 'closed' : 'unreadable';
            }
            markAnswered(q, null, how);
          }
        }
        break;

      case 'artifact':
        addArtifact(view, p, ev.ts);
        view.items.push({ key: key, kind: 'artifact', path: str(p.path), version: p.version || 1, note: str(p.note), v: 0 });
        break;

      case 'todo':
        view.todo = Array.isArray(p.items) ? p.items : [];
        view.planPending = view.todo.some(function (t) { return t && t.status !== 'done' && t.status !== 'completed'; });
        break;

      case 'question':
        view.items.push({ key: key, kind: 'question', sid: view.sid, seq: seq, callId: p.call_id || '', question: str(p.question),
                          options: Array.isArray(p.options) ? p.options.map(str) : [], answered: false, answer: '', v: 0,
                          hc: p.kind === 'human_check', what: str(p.what), host: str(p.host), url: str(p.url),
                          detached: seq != null && seq === view.detachedHandoff,
                          handoffEpoch: seq != null && seq === view.detachedHandoff ? view.handoffEpoch : undefined });
        break;

      case 'answer':
        markAnswered(findQuestion(view, p.call_id, p.question_seq), str(p.text),
          p.auto ? 'auto' : p.timeout ? 'timeout' : p.tab_closed ? 'tab_closed' : p.closed ? 'closed' : '');
        break;

      case 'memory':
        // 新格式带 op、origin、log_id；旧格式只有 text，按"记住了"显示
        view.items.push({ key: key, kind: 'memory', op: p.op === 'replace' || p.op === 'remove' ? p.op : 'add',
                          origin: p.origin === 'review' ? 'review' : str(p.origin) || 'chat', text: str(p.text),
                          before: p.before == null ? '' : str(p.before), target: str(p.target),
                          logId: p.log_id == null || p.log_id === '' ? null : p.log_id,
                          undone: p.log_id != null && p.log_id !== '' && !!view.undoneLogs[str(p.log_id)], v: 0 });
        break;

      case 'memory_undo': {
        // 撤销成功后后端记的事件：把对应的记忆提示标成已撤销，本身不显示
        if (p.log_id == null || p.log_id === '') break;
        var lid = str(p.log_id);
        view.undoneLogs[lid] = true;
        view.items.forEach(function (x) {
          if (x.kind === 'memory' && x.logId != null && str(x.logId) === lid && !x.undone) { x.undone = true; touch(x); }
        });
        break;
      }

      case 'skill':
        // learned：后台回顾自己学的（版本 27）；patched：改了一处（不是整个重写）
        view.items.push({ key: key, kind: 'skill', name: str(p.name), description: str(p.description), updated: !!p.updated,
                          installed: !!p.installed, origin: str(p.origin), learned: !!p.learned, patched: !!p.patched, v: 0 });
        view.items.forEach(function (x) { if (x.kind === 'suggest' && x.what === 'save_skill' && !x.done) { x.done = true; touch(x); } });
        break;

      case 'suggestion':
        if (!p.text && p.kind !== 'save_skill') break;
        view.items.push({ key: key, kind: 'suggest', what: str(p.kind),
                          text: str(p.text) || '这次的做法可以存成技能，下次同类的事直接照做。', done: false, v: 0 });
        break;

      case 'status':
        view.reconnecting = '';
        view.status = p.status || view.status;
        if (p.verification_gap === 'file') view.fileGap = true;
        if (p.verification_gap === 'goal') view.goalGap = true;
        if (seq != null && ['paused', 'cancelled', 'failed'].indexOf(view.status) >= 0) view.turnSeq = Math.max(view.turnSeq || 0, seq);
        if (view.status !== 'running') view.autoCompactSince = null;
        view.reason = p.reason ? str(p.reason) : (view.status === 'paused' ? view.reason : '');
        if (view.status !== 'running') dropStream(view);
        if (view.status === 'running') turnResume(view, ev.ts); else turnPause(view, ev.ts);
        break;

      case 'queue':
        // 排着还没处理的消息（docs/进度和排队.md）：每次给的是整个队列
        view.queue = normalizeQueue(p.items);
        break;

      case 'notice':
        if (p.question_seq != null && Object.prototype.hasOwnProperty.call(HANDOFF_RESULTS, p.handoff_result)) {
          var card = findQuestion(view, null, p.question_seq);
          if (card && card.what === 'manual') {
            card.handoffResult = p.handoff_result;
            touch(card);
            break;
          }
        }
        if (p.file_coverage) view.fileGap = true;
        if (p.goal_incomplete) view.goalGap = true;
        // 兼容旧版保存的暂停提示。历史记录只描述当时发生的事，当前能否继续由任务状态决定。
        var noticeText = str(p.text);
        if (/^程序重新启动过，这个任务已暂停。已完成的步骤都在下面，点继续接着做。$/.test(noticeText)) {
          noticeText = '上次运行在程序退出时中断，已保留进度。';
        }
        view.items.push({ key: key, kind: 'note', tone: p.file_coverage || p.goal_incomplete ? 'coverage' : 'notice', text: noticeText, v: 0 });
        break;

      case 'loop_guard': {
        // 第 3.8 节：同样的调用重复了，程序拦下了这一次。那一步标"重复的调用，已拦下"
        it = toolItem(view, p.call_id, p.tool, null);
        it.looped = Math.max(1, parseInt(p.count, 10) || 1);
        touch(it);
        break;
      }

      case 'grounding': {
        // 回答说完之后程序核对数字的结果（规格 9.3）：按 msg_seq 挂到那条回答上
        var g = normGrounding(p), ms = parseInt(p.msg_seq, 10);
        if (!g || !(ms > 0)) break;
        view.grounding[ms] = g;
        view.items.forEach(function (x) { if (x.kind === 'assistant' && x.seq === ms) touch(x); });
        break;
      }

      case 'feedback': {
        var fb = normFeedback(p);
        if (!fb || !fb.seq) break;
        view.feedback[fb.seq] = { rating: fb.rating, note: fb.note };
        view.items.forEach(function (x) { if (x.kind === 'assistant' && x.seq === fb.seq) touch(x); });
        break;
      }

      case 'error':
        dropStream(view);
        view.items.push({ key: key, kind: 'note', tone: 'error', text: str(p.text), v: 0 });
        break;

      case 'summary_skipped':
        view.autoCompactSince = null;
        if (p.method === 'retained') view.items.push({ key: key, kind: 'summary_held',
          text: '模型摘要和本地清单都没有缩短这段上下文，因此沿用原消息。已保存的任务进度不受影响。',
          method: 'retained', stats: summaryStats(p), v: 0 });
        break;

      case 'summary':
        view.autoCompactSince = null;
        // manual：用户打 /compact 要求的（版本 26）；没有就是上下文快满时自动压的
        view.items.push({ key: key, kind: 'summary', text: str(p.text), manual: !!p.manual, focus: str(p.focus),
          method: str(p.method), reason: str(p.reason), attempts: Number(p.attempts) || 0,
          stats: summaryStats(p), v: 0 });
        break;

      case 'compact':
        if (p.automatic) {
          view.autoCompactSince = p.state === 'started' ? (typeof ev.ts === 'number' ? ev.ts : Date.now() / 1000) : null;
          break;
        }
        // 手动整理（/整理、/compact）。queued（正在做事，排着）、started 只推送不落账；
        // done 收掉"正在整理"，把用时和腾出了多少记到刚才那条摘要上；failed 留一行出错；cancelled 是用户点了停止
        if (p.state === 'queued') view.compactQueued = true;
        else if (p.state === 'started') {
          view.compacting = true;
          view.compactQueued = false;
          view.compactSince = typeof ev.ts === 'number' ? ev.ts : Date.now() / 1000;
        } else if (p.state === 'done' || p.state === 'failed' || p.state === 'cancelled') {
          var wasBusy = view.compacting || view.compactQueued;
          view.compacting = false;
          view.compactQueued = false;
          view.compactSince = null;
          if (p.state === 'failed') view.items.push({ key: key, kind: 'note', tone: 'error', text: str(p.error) || '整理失败。', v: 0 });
          else if (p.state === 'cancelled') view.items.push({ key: key || ('cc' + view.items.length), kind: 'note', tone: 'notice', text: '整理停下了，对话内容没有变。', v: 0 });
          else if (p.compacted) {
            for (var ci = view.items.length - 1; ci >= 0; ci--) {
              var sm = view.items[ci];
              if (sm.kind !== 'summary') continue;
              sm.manual = true;
              if (typeof p.secs === 'number') sm.secs = p.secs;
              if (typeof p.before === 'number' && typeof p.after === 'number') { sm.before = p.before; sm.after = p.after; }
              touch(sm);
              break;
            }
          } else if (wasBusy) view.items.push({ key: key, kind: 'note', tone: 'notice', text: '对话还很短，没有需要整理的。', v: 0 });
        }
        break;

      default:
        break;
    }
    return view;
  }

  function findQuestion(view, callId, questionSeq) {
    for (var i = view.items.length - 1; i >= 0; i--) {
      var q = view.items[i];
      if (q.kind !== 'question' || (callId && q.callId && q.callId !== callId)) continue;
      if (questionSeq != null ? q.seq === questionSeq : (q.hc || !q.answered)) return q;
    }
    return null;
  }

  function markAnswered(q, text, how) {
    if (!q || (q.answered && !how)) return;
    q.answered = true;
    if (text != null) q.answer = text;
    if (how) q.how = how;
    touch(q);
  }

  /** 正在等你完成的人机验证（docs/操控电脑.md 9.8）：有就返回那个提问。 */
  function openHumanCheck(view) {
    if (!view || view.status !== 'waiting_input') return null;
    for (var i = view.items.length - 1; i >= 0; i--) {
      var q = view.items[i];
      if (q.kind === 'question') return q.hc && !q.answered ? q : null;
    }
    return null;
  }

  function pickedHandoff(view, pick) {
    var q = openHumanCheck(view);
    return q && pick && view.sid === pick.sid && q.seq === pick.handoffSeq ? q : null;
  }

  var HANDOFF_DONE = '我做完了，继续';
  var HANDOFF_RESULTS = {
    read: '你已交还网页，Agent 已重新读取了原网页。',
    still_blocked: '交还后重新查看，原网页仍在要求验证。',
    closed: '原网页连接已断开，无法核实网页上的操作。',
    unreadable: '交还后仍读不到原网页，无法核实这一步是否完成。',
    giveup: '你已结束网页接手，这一步未确认。'
  };

  /** 人机验证那张卡片收起来以后的一句话。 */
  function humanCheckDone(q) {
    q = q || {};
    if (q.handoffResult) return HANDOFF_RESULTS[q.handoffResult];
    if (q.how === 'auto') return '人机验证：你完成了，自动接着做了。';
    if (q.how === 'tab_closed') return '任务网页已关闭，请重新打开网页。';
    if (q.how === 'timeout') return '人机验证：等了 15 分钟没有完成，停下了。';
    if (q.how === 'closed') return '程序重启过，无法核实这一步是否完成。请重新打开任务网页。';
    if (q.how === 'still_blocked') return q.what === 'password' || q.what === 'code' ?
      '交还后重新查看，原网页仍停留在输入表单。' : '交还后重新查看，原网页仍在要求验证。';
    if (q.how === 'unreadable') return '暂时读不到任务网页，无法核实这一步是否完成。';
    if (!q.answered || !q.answer) return '网页接手已停止。';
    if (q.answer === HANDOFF_DONE) return '你已交还网页，让 Agent 检查这一步的结果。';
    return '网页接手已结束。你说「' + clip(str(q.answer), 40) + '」。';
  }

  function sameOpenHandoff(view, q) {
    var current = openHumanCheck(view);
    return !!(current && q.sid && q.seq > 0 && q.callId && current.sid === q.sid && current.seq === q.seq &&
      current.callId === q.callId && current.handoffEpoch === q.handoffEpoch);
  }

  function sendHandoffAnswer(q, text, web, currentView, request, readDialog) {
    if (!sameOpenHandoff(currentView(), q)) return Promise.resolve();
    var ready = text === HANDOFF_DONE ? webInputSettled(web, q.sid) : Promise.resolve([]);
    if (text === HANDOFF_DONE && !q.detached && readDialog) {
      // 一次员工点击可能一直在等它打开的弹框。检查弹框和等输入须同时进行。
      var checks = web.handoffDialogChecks || (web.handoffDialogChecks = new Set());
      var check, blocked = new Promise(function (_, reject) {
        check = function (sid) {
          if (sid !== q.sid) return;
          return readDialog(sid).then(function (dialog) {
            if (dialog && sameOpenHandoff(currentView(), q)) {
              var error = new Error('请先处理网页弹框，再点「我做完了，继续」。');
              error.handoffDialog = true;
              reject(error);
            }
          }, reject);
        };
      });
      checks.add(check);
      ready = Promise.race([blocked, Promise.all([ready, check(q.sid)]).then(function (r) { return r[0]; })])
        .finally(function () { checks.delete(check); });
    }
    return ready.then(function (results) {
      if (!sameOpenHandoff(currentView(), q)) return;
      if (results.includes(false)) throw new Error('有网页操作没能送达。请核对网页上的结果，再点交还。');
      var body = { question_seq: q.seq, call_id: q.callId, text: text };
      if (q.handoffEpoch) body.handoff_epoch = q.handoffEpoch;
      return request('POST', '/api/sessions/' + encodeURIComponent(q.sid) + '/handoff-answer', body);
    });
  }

  /** 用 GET /api/sessions/<id> 里的 pending（等批准的动作）补齐视图。 */
  function applyPending(view, pending) {
    if (!Array.isArray(pending)) return view;
    pending.forEach(function (a) {
      if (!a || typeof a !== 'object') return;
      var it = toolItem(view, a.call_id, a.tool, a.args);
      if (it.state === 'done' || it.state === 'failed' || it.state === 'voided' || it.state === 'denied') return;
      it.state = 'awaiting';
      it.actionId = a.id || a.action_id || it.actionId;
      it.risk = a.risk || it.risk;
      if (a.args) it.args = parseArgs(a.args);
      if (a.display) it.display = mergeDisplay(it.display, a.display);
      touch(it);
    });
    return view;
  }

  function buildView(session, events, pending, artifacts, queue) {
    var v = newView(session);
    (events || []).forEach(function (e) { reduceEvent(v, e); });
    v.queue = normalizeQueue(queue);
    if (session && session.status) v.status = session.status;
    if (v.status === 'done' && session && session.meta) {
      if (session.meta.verification_gap === 'file') v.fileGap = true;
      if (session.meta.verification_gap === 'goal') v.goalGap = true;
    }
    if (session && session.meta && session.meta.reason) v.reason = session.meta.reason;
    if (session && session.title) v.title = session.title;
    applyPending(v, pending);
    (artifacts || []).forEach(function (a) { if (a) addArtifact(v, a, a.created); });
    return v;
  }

  /** 现在需要用户做的事。 */
  function attention(view) {
    var approvals = [], question = null;
    view.items.forEach(function (it) {
      if (it.kind === 'tool' && it.state === 'awaiting') approvals.push(it);
      if (it.kind === 'question' && !it.answered) question = it;
    });
    if (view.status !== 'waiting_input') question = null;
    return { approvals: approvals, question: question, paused: view.status === 'paused' || view.status === 'failed' };
  }

  /* ---------------- 任务列表 ---------------- */

  /** 把一条事件应用到任务列表上。返回 {changed, unknown}，unknown 表示列表里没有这个任务（需要重新拉列表）。 */
  function applyListEvent(sessions, ev) {
    var res = { changed: false, unknown: false };
    if (!ev || !Array.isArray(sessions)) return res;
    var sid = ev.session_id || ev.sid;
    if (!sid) return res;
    var s = null;
    for (var i = 0; i < sessions.length; i++) if (sessions[i].id === sid) { s = sessions[i]; break; }
    if (!s) {
      res.unknown = ev.type === 'user_message' || ev.type === 'status';
      return res;
    }
    var p = ev.payload || {};
    if (typeof ev.seq === 'number' && (ev.type === 'user_message' ||
        (ev.type === 'status' && ['paused', 'cancelled', 'failed'].indexOf(p.status) >= 0))) {
      s.turn_seq = Math.max(s.turn_seq || 0, ev.seq);
    }
    if (ev.type === 'user_message' && s.meta && s.meta.archived && (!ev.ts || ev.ts >= s.updated)) {
      delete s.meta.archived;  // 新消息会自动移回，断线后补发的历史消息不算
      res.changed = true;
    }
    if (ev.type === 'status' && p.status && (p.status !== s.status || verificationText(s.meta) !== verificationText(p))) {
      s.status = p.status;
      if (!s.meta || typeof s.meta !== 'object') s.meta = {};
      s.meta.reason = p.reason || '';
      if (p.status === 'done' && verificationText(p)) s.meta.verification_gap = p.verification_gap;
      else delete s.meta.verification_gap;
      res.changed = true;
    }
    // 后台回顾记下的东西不算任务有新进展，免得它跳到列表顶上
    var quiet = ev.type === 'assistant_delta' || ev.type === 'suggestion' || ev.type === 'memory_undo' ||
      (ev.type === 'memory' && p.origin === 'review');
    if (ev.ts && !quiet && (!s.updated || ev.ts > s.updated)) {
      s.updated = ev.ts;
      res.changed = true;
    }
    if (res.changed) sessions.sort(function (a, b) { return (b.updated || 0) - (a.updated || 0); });
    return res;
  }

  /* ---------------- 小工具 ---------------- */

  function groupTemplates(list) {
    var groups = [], idx = {};
    (Array.isArray(list) ? list : []).forEach(function (t) {
      if (!t || !t.prompt) return;
      var role = str(t.role) || '通用';
      if (!(role in idx)) { idx[role] = groups.length; groups.push({ role: role, items: [] }); }
      // 第 6 节：id、params、source 原样带着（带参数的点了弹表单；"我的模板"按 source 认）
      groups[idx[role]].items.push({ title: str(t.title) || clip(t.prompt, 24), prompt: str(t.prompt),
        id: t.id != null ? str(t.id) : '', params: Array.isArray(t.params) ? t.params : null, source: str(t.source), mode: str(t.mode), role: role });
    });
    return groups;
  }

  function pad(n) { return n < 10 ? '0' + n : '' + n; }

  /** ts 是秒（后端 time.time()）。 */
  function formatTime(ts, nowMs) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    if (isNaN(d.getTime())) return '';
    var now = new Date(nowMs || Date.now());
    var hm = pad(d.getHours()) + ':' + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return '今天 ' + hm;
    var y = new Date(now.getTime() - 86400000);
    if (d.toDateString() === y.toDateString()) return '昨天 ' + hm;
    var md = (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + hm;
    return d.getFullYear() === now.getFullYear() ? md : d.getFullYear() + '年' + md;
  }

  function relativeTime(ts, nowMs) {
    if (!ts) return '';
    var diff = ((nowMs || Date.now()) / 1000) - ts;
    if (diff < 60) return '刚刚';
    if (diff < 3600) return Math.floor(diff / 60) + ' 分钟前';
    if (diff < 86400) return Math.floor(diff / 3600) + ' 小时前';
    if (diff < 86400 * 7) return Math.floor(diff / 86400) + ' 天前';
    var d = new Date(ts * 1000);
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  var WEEKDAY = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

  function dayStart(ms) { var d = new Date(ms); d.setHours(0, 0, 0, 0); return d.getTime(); }

  /** 侧栏对话列表按时间分组：今天、昨天、近 7 天、更早。sessions 已按更新时间排好。返回 [{label, items}]。 */
  function groupSessions(sessions, nowMs) {
    var now = nowMs || Date.now(), today = dayStart(now), out = [], idx = {};
    (Array.isArray(sessions) ? sessions : []).forEach(function (s) {
      if (!s) return;
      var ms = (Number(s.updated) || 0) * 1000;
      var label = !ms ? '更早' : ms >= today ? '今天' : ms >= today - 86400000 ? '昨天' : ms >= today - 6 * 86400000 ? '近 7 天' : '更早';
      if (!(label in idx)) { idx[label] = out.length; out.push({ label: label, items: [] }); }
      out[idx[label]].items.push(s);
    });
    var order = ['今天', '昨天', '近 7 天', '更早'];
    return out.sort(function (a, b) { return order.indexOf(a.label) - order.indexOf(b.label); });
  }

  /** 侧栏每一项右边的时间：今天、昨天显示几点，近 7 天显示星期几，更早显示几月几日。 */
  function listTime(ts, nowMs) {
    if (!ts) return '';
    var ms = ts * 1000, d = new Date(ms);
    if (isNaN(d.getTime())) return '';
    var today = dayStart(nowMs || Date.now());
    if (ms >= today - 86400000) return pad(d.getHours()) + ':' + pad(d.getMinutes());
    if (ms >= today - 6 * 86400000) return WEEKDAY[d.getDay()];
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  /** 步骤用了多久："40 秒"、"1 分 12 秒"、"1 小时 3 分"。 */
  function formatElapsed(sec) {
    if (typeof sec !== 'number' || !isFinite(sec) || sec < 0) return '';
    sec = Math.round(sec);
    if (sec < 60) return sec + ' 秒';
    if (sec < 3600) return Math.floor(sec / 60) + ' 分' + (sec % 60 ? ' ' + (sec % 60) + ' 秒' : '');
    var m = Math.floor((sec % 3600) / 60);
    return Math.floor(sec / 3600) + ' 小时' + (m ? ' ' + m + ' 分' : '');
  }

  /** 新对话页的问候：按几点换。 */
  function greeting(hour) {
    if (hour >= 5 && hour < 12) return '上午好';
    if (hour >= 12 && hour < 18) return '下午好';
    return '晚上好';
  }

  function formatSize(n) {
    if (n == null || isNaN(n)) return '';
    n = Number(n);
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + ' KB';
    return (n / 1024 / 1024).toFixed(1) + ' MB';
  }

  function fileName(p) {
    var s = str(p).replace(/\\/g, '/').replace(/\/+$/, '');
    var i = s.lastIndexOf('/');
    return i >= 0 ? s.slice(i + 1) : s;
  }

  /** 结果文字如果是 JSON，就排版一下，方便看。 */
  function prettyResult(s) {
    s = str(s);
    var t = s.trim();
    if ((t.charAt(0) === '{' || t.charAt(0) === '[') && t.length < 200000) {
      try { return JSON.stringify(JSON.parse(t), null, 2); } catch (e) { /* 不是 JSON */ }
    }
    return s;
  }

  /** 命令面板的匹配：连续子串优先，其次按顺序出现的字符。 */
  function matchScore(query, text) {
    var q = str(query).toLowerCase().replace(/\s+/g, '');
    var t = str(text).toLowerCase();
    if (!q) return 1;
    var i = t.indexOf(q);
    if (i >= 0) return 100 - Math.min(i, 50);
    var pos = 0;
    for (var k = 0; k < q.length; k++) {
      pos = t.indexOf(q.charAt(k), pos);
      if (pos < 0) return 0;
      pos++;
    }
    return 10;
  }

  function filterCommands(items, query) {
    return (items || []).map(function (it, i) {
      return { it: it, i: i, s: matchScore(query, (it.label || '') + ' ' + (it.keywords || '') + ' ' + (it.hint || '')) };
    }).filter(function (x) { return x.s > 0; })
      .sort(function (a, b) { return b.s - a.s || a.i - b.i; })
      .map(function (x) { return x.it; });
  }

  /* ---------------- 斜杠指令（纯逻辑） ----------------
   * 输入框第一个字符是 / ／ 、（中文输入法按 / 键常出这两个）时当指令开头。
   * when：any 任何时候；session 打开了对话；running 正在做；stopped 停下或出错。
   * arg：参数提示；argNeed 为真时必须写参数；pick 为真时不带参数就在菜单里列出可选项。
   */
  var SLASH_COMMANDS = [
    { id: 'new', name: '新对话', alias: 'new', desc: '在当前工作区开始对话', py: 'xinduihua xdh', when: 'any' },
    { id: 'resume', name: '找回任务', alias: 'resume', desc: '找回中断的任务，输入“继续”后恢复', py: 'zhaohuirenwu zhrw', when: 'any' },
    { id: 'stop', name: '停止', alias: 'stop', desc: '停下正在做的事', py: 'tingzhi tz', when: 'running' },
    { id: 'continue', name: '继续', alias: 'continue', desc: '接着做', py: 'jixu jx', when: 'stopped' },
    // 版本 26（照 Codex 的 /compact）：回车一次就执行；正在做事时也能用（下一步之前整理）
    { id: 'compact', name: '整理', alias: 'compact', desc: '把前面的过程压成摘要，腾出上下文', arg: '[要保留的重点]', go: true, py: 'zhengli zl', when: 'session' },
    { id: 'retry', name: '重来', alias: 'retry', desc: '分出一个新对话，把上一句原样再发一遍（原来的对话不动）', py: 'chonglai cl', when: 'session' },
    { id: 'fork', name: '分支', alias: 'fork', desc: '分出一个新对话，上一句放进输入框让你改了再发', py: 'fenzhi fz', when: 'session' },
    { id: 'rename', name: '改名', alias: 'rename', desc: '改这个对话的标题', arg: '<新标题>', argNeed: true, py: 'gaiming gm', when: 'session' },
    { id: 'export', name: '导出', alias: 'export', desc: '导出对话记录', py: 'daochu dc', when: 'session' },
    { id: 'delete', name: '删除', alias: 'delete', desc: '删除这个对话（先确认）', py: 'shanchu sc', when: 'session' },
    { id: 'search', name: '搜索', alias: 'search', desc: '搜以前的对话', arg: '<词>', argNeed: true, py: 'sousuo ss', when: 'any' },
    { id: 'remember', name: '记住', alias: 'remember', desc: '直接记进"关于我"', arg: '<内容>', argNeed: true, py: 'jizhu jz', when: 'any' },
    { id: 'memory', name: '记忆', alias: 'memory', desc: '打开记忆页', py: 'jiyi jy', when: 'any' },
    { id: 'skills', name: '技能', alias: 'skills', desc: '打开技能页', py: 'jineng jn', when: 'any' },
    { id: 'save-skill', name: '存成技能', alias: 'save-skill', desc: '把这次的做法存成技能', py: 'cunchengjineng ccjn', when: 'session' },
    { id: 'install-skill', name: '装技能', alias: 'install-skill', desc: '通过地址或关键词查找并安装技能', arg: '<仓库、网址、文件夹，或者几个词>', argNeed: true,
      py: 'zhuangjineng zjn', when: 'any' },
    { id: 'restore', name: '恢复', alias: 'restore', desc: '把文件恢复成被改动或删除之前的样子', arg: '[文件名]', go: true, py: 'huifu hf', when: 'any' },
    { id: 'file', name: '上传附件', alias: 'file', desc: '从电脑选文件，上传副本到工作区', py: 'shangchuanfujian scfj', when: 'any' },
    { id: 'folder', name: '打开文件夹', alias: 'folder', desc: '选择已有文件夹作为工作区', py: 'wenjianjia wjj', when: 'any' },
    { id: 'templates', name: '模板', alias: 'templates', desc: '预览并填写提示词，不自动发送', arg: '[关键词]', go: true, py: 'muban mb', when: 'any' },
    { id: 'mode', name: '批准', alias: 'mode', desc: '设置操作前何时需要确认', arg: '[每步都问|自动|全放行]', pick: true, py: 'pizhun pz', when: 'any' },
    { id: 'theme', name: '主题', alias: 'theme', desc: '切换界面外观', arg: '[主题名]', pick: true, py: 'zhuti zt', when: 'any' },
    { id: 'model', name: '模型', alias: 'model', desc: '查看可用模型，切换模型服务', arg: '[模型名]', go: true, py: 'moxing mx', when: 'any' },
    { id: 'status', name: '状态', alias: 'status', desc: '模型、内核、上下文和记忆用量', py: 'zhuangtai zt', when: 'any' },
    { id: 'schedule', name: '定时', alias: 'schedule', desc: '打开定时页', py: 'dingshi ds', when: 'any' },
    { id: 'kb', name: '资料', alias: 'kb', desc: '打开资料页', py: 'ziliao zl', when: 'any', space: [''] },
    { id: 'library', name: '知识库', alias: 'library', desc: '打开知识库页：资料库、检索测试、标准答案', py: 'zhishiku zsk', when: 'any', space: ['cariai', 'hspace'] },
    { id: 'scope', name: '范围', alias: 'scope', desc: '选这次查哪些资料库', arg: '[资料库名|全部]', py: 'fanwei fw', when: 'any', space: ['hspace'] },
    { id: 'deep', name: '深入', alias: 'deep', desc: '深入研究：拆成小问题、多种问法查，写成有结构的回答', arg: '<问题>', argNeed: true, py: 'shenru sr', when: 'idle-or-new', space: ['hspace'] },
    { id: 'settings', name: '设置', alias: 'settings', desc: '打开设置页', py: 'shezhi sz', when: 'any' },
    { id: 'help', name: '帮助', alias: 'help', desc: '列出全部指令', py: 'bangzhu bz', when: 'any' }
  ];

  var SLASH_CHARS = '/／、';

  /** 输入框的值 → 指令的样子。不是指令开头时返回 null。
   *  {name: 指令名（可能为空）, arg: 参数（去掉首尾空白）, spaced: 名字后面有没有空白（在写参数了）} */
  function parseSlash(value) {
    var v = str(value);
    if (!v || SLASH_CHARS.indexOf(v.charAt(0)) < 0) return null;
    var rest = v.slice(1);
    var m = /^(\S*)(\s[\s\S]*)?$/.exec(rest);
    var name = m ? m[1] : '';
    var tail = m && m[2] ? m[2] : '';
    return { name: name, arg: tail.trim(), spaced: tail.length > 0 };
  }

  /** 这个指令在当前状态下有没有意义。ctx = {session: 打开了对话, status: 对话状态, mode: 工作模式（老后端为 ''）}
   *  cmd.space：只在这几个模式里有（'' 表示老后端）；不写就是哪里都有。 */
  function slashAvailable(cmd, ctx) {
    ctx = ctx || {};
    if (Array.isArray(cmd.space) && cmd.space.indexOf(str(ctx.mode)) < 0) return false;
    var w = cmd.when || 'any';
    if (w === 'idle-or-new') return !ctx.session || !isActive(ctx.status || 'idle');
    if (w === 'any') return true;
    if (!ctx.session) return false;
    var st = ctx.status || 'idle';
    if (w === 'running') return isActive(st);
    if (w === 'stopped') return canResume(st, ctx.queueCount);
    if (w === 'session') return true;
    if (w === 'idle') return !isActive(st);
    return false;
  }

  function canResume(status, queueCount) {
    return status === 'paused' || status === 'failed' || ((status === 'done' || status === 'idle') && queueCount > 0);
  }

  /** 全部可用的指令：内置（按状态过滤）+ 技能 + 模板。每项 {group: cmd|skill|tpl, name, alias, desc, arg, …} */
  function slashCommands(ctx, skills, templates) {
    var out = [];
    SLASH_COMMANDS.forEach(function (c) {
      if (slashAvailable(c, ctx)) out.push(Object.assign({ group: 'cmd' }, c));
    });
    var seen = { '文件': 1, '文件夹': 1, approval: 1 };
    out.forEach(function (c) { seen[c.name.toLowerCase()] = 1; seen[c.alias.toLowerCase()] = 1; });
    (Array.isArray(skills) ? skills : []).forEach(function (s) {
      var n = s && str(s.name);
      if (!n || /\s/.test(n) || seen[n.toLowerCase()]) return;   // 和内置指令重名的技能不做成指令，免得抢掉内置的
      seen[n.toLowerCase()] = 1;
      out.push({ group: 'skill', id: 'skill', name: n, alias: '', desc: (s.source === 'shared' ? '公司 · ' : '') + (str(s.description) || '技能'), arg: '[要求]', skill: n, source: str(s.source) });
    });
    (Array.isArray(templates) ? templates : []).forEach(function (g) {
      (g && Array.isArray(g.items) ? g.items : []).forEach(function (t) {
        var n = str(t.title).replace(/\s+/g, '');
        if (!n || seen[n.toLowerCase()]) return;
        seen[n.toLowerCase()] = 1;
        out.push({ group: 'tpl', id: 'tpl', name: n, alias: '', desc: clip(t.prompt, 60), prompt: str(t.prompt), role: str(g.role), tpl: t,
                   arg: tplParams(t).length ? tplParams(t).length + ' 项填空' : '预览' });
      });
    });
    return out;
  }

  /** 按输入筛选：中文名、英文别名优先，说明里的字也算（只认连续出现）。同组的排在一起，组内按匹配程度排。 */
  // 旧名称只做解析，不作为菜单项或帮助文字展示。/file 始终只打开上传选择器。
  function slashAlias(q, list) {
    if (q === '文件') return 'file';
    if (q === '文件夹') return 'folder';
    if (q === 'approval') return 'mode';
    if (q === 'kb' && (list || []).some(function (c) { return c.id === 'library' && c.group === 'cmd'; })) return 'library';
    return q;
  }

  function filterSlash(list, query) {
    var q = str(query).toLowerCase().replace(/\s+/g, '');
    q = slashAlias(q, list);
    var scored = (list || []).map(function (c, i) {
      if (!q) return { c: c, i: i, s: 1 };
      var n = c.name.toLowerCase(), a = str(c.alias).toLowerCase();
      var s = 0;
      if (n === q || a === q) s = 300;
      else if (n.indexOf(q) === 0 || (a && a.indexOf(q) === 0)) s = 200;
      else s = Math.max(matchScore(q, n), a ? matchScore(q, a) : 0);
      // 拼音全拼和首字母（只有内置指令有）：排在中文名和英文别名之后
      if (s < 200 && c.py) {
        var ps = 0;
        str(c.py).split(' ').forEach(function (p) {
          if (p === q) ps = Math.max(ps, 150);
          else if (p.indexOf(q) === 0) ps = Math.max(ps, 120);
        });
        s = Math.max(s, ps);
      }
      if (!s && str(c.desc).toLowerCase().indexOf(q) >= 0) s = 5;
      return { c: c, i: i, s: s };
    }).filter(function (x) { return x.s > 0; });
    // 组的顺序：组里最好的匹配越好越靠前；一样好时按 指令、技能、模板
    var order = { cmd: 0, skill: 1, tpl: 2 }, best = {};
    scored.forEach(function (x) { best[x.c.group] = Math.max(best[x.c.group] || 0, x.s); });
    scored.sort(function (a, b) {
      return (best[b.c.group] - best[a.c.group]) || (order[a.c.group] || 0) - (order[b.c.group] || 0) || b.s - a.s || a.i - b.i;
    });
    return scored.map(function (x) { return x.c; });
  }

  /** 名字（中文名或别名，不分大小写）完全对上的指令；找不到返回 null。 */
  function findSlash(list, name) {
    var n = slashAlias(str(name).toLowerCase(), list);
    if (!n) return null;
    for (var i = 0; i < (list || []).length; i++) {
      var c = list[i];
      if (c.name.toLowerCase() === n || (c.alias && c.alias.toLowerCase() === n)) return c;
    }
    return null;
  }

  /** 回车时输入框里的指令要做什么。
   *  → null：不是指令开头，照常发送
   *  → {kind:'unknown'}：没有这个指令，当普通消息发
   *  → {kind:'unavailable', cmd}：有这个指令，但现在用不了（比如没在运行时 /停止）
   *  → {kind:'need-arg', cmd}：要写参数
   *  → {kind:'run', cmd, arg} */
  function resolveSlash(value, list) {
    var p = parseSlash(value);
    if (!p) return null;
    var cmd = findSlash(list, p.name);
    if (!cmd) {
      var builtin = findSlash(SLASH_COMMANDS, p.name);
      return builtin ? { kind: 'unavailable', cmd: builtin, arg: p.arg } : { kind: 'unknown' };
    }
    if (cmd.argNeed && !p.arg) return { kind: 'need-arg', cmd: cmd, arg: '' };
    return { kind: 'run', cmd: cmd, arg: p.arg };
  }

  /** 确认菜单里的一项后，输入框里该放的文字；返回 null 表示直接执行。 */
  function slashFill(cmd) {
    if (!cmd) return null;
    if (cmd.group === 'tpl') return cmd.prompt;
    // go：参数可写可不写、不写时卡片里自己有得选的指令（/模型、/恢复）。回车一次就执行，不用先补全再回车
    if (cmd.go) return null;
    if (cmd.group === 'skill' || cmd.arg) return '/' + cmd.name + ' ';
    return null;
  }

  /** 发消息的请求体。skill 有值时带上 "skill"（文字可以为空）。 */
  function messageBody(text, opts) {
    opts = opts || {};
    var body = { text: str(text) };
    if (opts.images && opts.images.length) body.images = opts.images;
    if (opts.files && opts.files.length) body.files = opts.files;
    if (opts.skill) body.skill = str(opts.skill);
    return body;
  }

  /** 批准方式：按中文名或 id 找。 */
  function matchMode(modes, arg) {
    var a = str(arg).trim().toLowerCase();
    if (!a) return null;
    for (var i = 0; i < (modes || []).length; i++) {
      if (modes[i].id === a || modes[i].label.toLowerCase() === a) return modes[i];
    }
    var hits = (modes || []).filter(function (m) { return m.label.indexOf(a) >= 0; });
    return hits.length === 1 ? hits[0] : null;
  }

  /** 主题：按名字或 id 找。"跟随系统""auto" → 'auto'。找不到返回 null。 */
  function matchTheme(list, arg) {
    var a = str(arg).trim().toLowerCase().replace(/\s+/g, ' ');
    if (!a) return null;
    if (a === 'auto' || a === '跟随系统' || a === '系统' || a === '自动') return 'auto';
    var flat = a.replace(/[\s_]+/g, '-');
    var arr = Array.isArray(list) ? list : [];
    for (var i = 0; i < arr.length; i++) {
      var t = arr[i] || {};
      if (str(t.id).toLowerCase() === flat || str(t.name).toLowerCase() === a) return str(t.id);
    }
    var hits = arr.filter(function (t) { return str(t.name).toLowerCase().indexOf(a) >= 0 || str(t.id).toLowerCase().indexOf(flat) >= 0; });
    return hits.length === 1 ? str(hits[0].id) : null;
  }

  /** /整理 的返回 → 要不要弹一句话。开始了、排上了都不弹：对话区底部那一行会说（版本 26）。 */
  function compactText(r) {
    if (r && (r.started || r.queued)) return '';
    if (r && r.compacted === false) return '对话还很短，没有需要整理的。';
    return '';
  }

  /** 12400 → "12.4K"；不到一千照写。 */
  function kTokens(n) {
    if (typeof n !== 'number' || !isFinite(n) || n < 0) return '';
    if (n < 1000) return String(Math.round(n));
    return (n / 1000).toFixed(1).replace(/\.0$/, '') + 'K';
  }

  /** 只读取本地记录的数值，原始服务报错和未采用的草稿不进界面。 */
  function summaryStats(p) {
    var bits = [], usage = p.usage || {};
    function valid(n) { return Number.isSafeInteger(n) && n > 0; }
    var retained = p.method === 'retained';
    if (valid(p.covered_messages)) bits.push((retained ? '检查了 ' : '整理了 ') + groupNum(p.covered_messages) + ' 条消息');
    if (retained && valid(p.estimated_before)) bits.push('原消息估算 ' + groupNum(p.estimated_before) + ' token');
    if (!retained && valid(p.estimated_before) && valid(p.estimated_after)) {
      bits.push('这部分上下文估算 ' + groupNum(p.estimated_before) + ' → ' + groupNum(p.estimated_after) + ' token');
    }
    if (valid(p.attempts)) bits.push('请求 ' + groupNum(p.attempts) + ' 次');
    if (valid(p.endpoints_used) && p.endpoints_used > 1) bits.push('使用 ' + groupNum(p.endpoints_used) + ' 个服务');
    if (valid(p.elapsed_ms) && p.elapsed_ms >= 1000) bits.push('用时 ' + formatElapsed(Math.round(p.elapsed_ms / 1000)));
    if (valid(usage.prompt_tokens)) bits.push('输入 ' + groupNum(usage.prompt_tokens) + ' token');
    if (valid(usage.completion_tokens)) bits.push('输出 ' + groupNum(usage.completion_tokens) + ' token');
    if (valid(p.output_limit)) bits.push('末次输出上限 ' + groupNum(p.output_limit) + ' token');
    return bits.join(' · ');
  }

  /** 摘要那一行的标题和后面的小字。手动整理：已整理上下文 · 用了 3 秒 · 12.4K → 1.8K；自动的照旧。 */
  function summaryHead(it) {
    it = it || {};
    var cause = { length: '达到输出上限', context: '输入超出窗口', empty: '模型返回空内容', tool_calls: '摘要夹带工具调用',
      filtered: '模型未提供内容', missing_finish: '未收到结束标记', finish: '模型提前结束', timeout: '请求超时',
      connection: '连接中断', busy: '模型服务繁忙', no_gain: '模型摘要没有缩短上下文' };
    var why = Object.prototype.hasOwnProperty.call(cause, it.reason) ? cause[it.reason] : '摘要未能生成';
    if (it.method === 'retained') return { title: '已保留原消息', meta: '整理后未节省空间',
      tip: '本次整理未替换原消息。点开查看用量。' };
    if (it.method === 'page_ledger') return { title: '已在本地整理逐页笔记', meta: '',
      tip: '合并了连续翻页记录，保留了观察笔记和未核实项。点开查看。' };
    if (it.method === 'local') return { title: '已用本地清单保留进度', meta: why,
      tip: '本次模型摘要未采用。可以展开查看原要求、工具记录和待处理项。完整会话仍在本机。' };
    var retried = it.method === 'model' && it.attempts > 1 ? why + '，重试后已整理' : '';
    if (!it.manual) return { title: '上下文快满了，较早的过程已整理成摘要', meta: retried,
      tip: '模型一次能看的内容有限。快装满时，前面的步骤自动压成一段摘要；你的原话和最近几步原样留着。点开看摘要。' };
    var bits = retried ? [retried] : [];
    if (it.secs >= 1) bits.push('用了 ' + formatElapsed(it.secs));
    if (typeof it.before === 'number' && typeof it.after === 'number' && it.before > it.after) bits.push(kTokens(it.before) + ' → ' + kTokens(it.after));
    return { title: '已整理上下文', meta: bits.join(' · '),
      tip: '你用 /compact 整理的：前面的过程压成了一段摘要，你最近说的几句话和最后一次答复原样留着。后面的数字是整理前后上下文占了多少 token。点开看摘要。' };
  }

  /** 对话区底部"正在整理"那一行的字。 */
  function compactLiveText(v) {
    v = v || {};
    if (v.autoCompactSince != null) return '正在整理上下文，完成后自动接着做…';
    if (v.compacting) return '正在整理上下文，给后面腾地方…';
    if (v.compactQueued) return '收到。手上这一步做完就整理上下文';
    return '';
  }

  /** 千位分隔。 */
  function groupNum(n) {
    if (typeof n !== 'number' || !isFinite(n)) return '';
    return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }

  /** {calls, prompt, completion} → "问了 12 次 · 发出 34,567 · 收回 2,345 token"。 */
  function tokenUsageText(u) {
    u = u && typeof u === 'object' ? u : {};
    var n = function (v) { return groupNum(Math.max(0, Number(v) || 0)); };
    return '问了 ' + n(u.calls) + ' 次 · 发出 ' + n(u.prompt) + ' · 收回 ' + n(u.completion) + ' token';
  }

  /** 要不要发系统通知（版本 21）：开着、页面不在眼前、状态刚变成"做完了 / 等你批准 / 等你回答 / 出错了"。
   *  返回 {title, body} 或 null。别的状态、状态没变、页面正看着这个对话时不打扰。 */
  function notifyFor(opts) {
    opts = opts || {};
    if (!opts.enabled || opts.before === opts.status) return null;
    if (opts.visible && opts.here) return null;
    var what = { done: verificationText(opts.meta) || '做完了', waiting_approval: '等你批准', waiting_input: '等你回答', failed: '出错了，停下了' }[opts.status];
    if (!what) return null;
    if (opts.status === 'done' && opts.before !== 'running') return null;      // 只在"正在做 → 做完"时说
    return { title: what, body: clip(opts.title || '对话', 60) };
  }

  function usedOf(u) {
    if (!u || typeof u !== 'object' || typeof u.used !== 'number') return '';
    var lim = typeof u.limit === 'number' ? u.limit : (typeof u.budget === 'number' ? u.budget : null);
    if (!lim) return groupNum(u.used);
    return groupNum(u.used) + ' / ' + groupNum(lim) + '（' + Math.min(999, Math.round(u.used / lim * 100)) + '%）';
  }

  /** /状态 卡片的行：[{label, value, mono}]。st 是 /status 的返回（没打开对话时为 null），info 是 /api/state。 */
  function statusRows(st, info, modeLabel, curMode) {
    st = st && typeof st === 'object' ? st : {};
    info = info && typeof info === 'object' ? info : {};
    var rows = [];
    // 有两种模式时第一行写现在在哪个模式（对话的模式优先）
    var modes = normalizeModes(info);
    if (modes.length) {
      var wm = findModeById(modes, str(st.mode).toLowerCase() || curMode || '') || modes[0];
      rows.push({ label: '模式', value: wm.name });
    }
    var model = str(st.model || info.model);
    // 新版后端：对话最近一次实际用的端点和模型，显示成"端点名 · 模型名"
    var epName = str(st.endpoint);
    var actual = (epName && model ? epName + ' · ' + model : model || epName) || '未知';
    if (st.last_route) {
      rows.push({ label: '上次请求', value: actual });
      if (windowText(st.last_route.window)) rows.push({ label: '上次窗口', value: windowText(st.last_route.window) });
      rows.push({ label: '首选模型', value: str((endpointRows(info)[0] || {}).model || info.model) || '未知' });
    } else rows.push({ label: '模型', value: actual });
    // 内核只写名字；过渡内核时下面一行小字指到设置页。给开发者看的原话（kernel_notice）只放在设置 → 高级
    var kn = st.kernel || info.kernel;
    rows.push(kn === 'langgraph' ? { label: '内核', value: 'LangGraph' }
      : { label: '内核', value: kernelLabel(kn), hint: kn === 'builtin' || !kn ? '详情见 设置 → 高级' : '' });
    if (st.context) rows.push({ label: '上下文', value: usedOf(st.context) || '未知', mono: true });
    if (windowText(st.window)) rows.push({ label: st.last_route ? '默认窗口' : '上下文大小', value: windowText(st.window) });
    if (st.window && typeof st.window.max_output === 'number' && st.window.max_output > 0) {
      rows.push({ label: '一次最多写', value: groupNum(st.window.max_output), mono: true });
    }
    if (typeof st.steps === 'number') rows.push({ label: '已做步数', value: groupNum(st.steps), mono: true });
    // 用量（版本 21）：问了模型几次、发出去和收回来各多少 token
    var us = st.usage && typeof st.usage === 'object' ? st.usage : null;
    if (us && us.session) rows.push({ label: '这个对话的用量', value: tokenUsageText(us.session), mono: true });
    if (us && us.children && us.children.calls > 0) rows.push({ label: '子代理用量（另计）', value: tokenUsageText(us.children), mono: true });
    if (us && us.today) rows.push({ label: '今天全部对话', value: tokenUsageText(us.today), mono: true });
    var mem = st.memory && typeof st.memory === 'object' ? st.memory : (info.memory && typeof info.memory === 'object' ? info.memory : null);
    if (mem) {
      if (mem.user) rows.push({ label: '关于我', value: usedOf(mem.user) || '未知', mono: true });
      if (mem.workspace) rows.push({ label: '本文件夹笔记', value: usedOf(mem.workspace) || '未知', mono: true });
    }
    if (st.approval_mode) rows.push({ label: '批准方式', value: modeLabel ? modeLabel(st.approval_mode) : str(st.approval_mode) });
    // 第 3.9 节：工具按需加载。带了几组、多少字符；展开看各组（showStatus 里画）
    var ts = normToolset(st.toolset);
    if (ts) rows.push({ label: '工具', value: toolsetLine(ts), toolset: ts });
    // 新版后端在对话状态里带 browser：{open, url, title}
    if (st.browser && typeof st.browser === 'object') {
      rows.push(st.browser.open
        ? { label: '浏览器', value: '开着' + (st.browser.title ? '：' + clip(st.browser.title, 40) : ''), hint: clip(st.browser.url, 80) }
        : { label: '浏览器', value: '没开' });
    }
    return rows;
  }

  /* ---------------- 模型能力和功能开关（GET /api/capabilities） ----------------
   * 不可用的原因一律用后端给的 reason 原话，界面不另写说法。
   * 老后端没有这个接口（404 / 405）时 capsFromError 给 {missing: true}：界面不显示"模型能力""能做的事"，什么都不置灰。
   */

  function triState(v) { return v === true ? true : v === false ? false : null; }
  function posNum(x) { return typeof x === 'number' && isFinite(x) && x > 0 ? Math.round(x) : null; }

  /** 一个模型（端点）的能力。pointing 是 "pixel" / "norm1000" / false / null。 */
  function normModel(m, i) {
    m = m && typeof m === 'object' ? m : {};
    var src = m.source && typeof m.source === 'object' ? m.source : {};
    var pointing = typeof m.pointing === 'string' && m.pointing ? m.pointing : m.pointing === true ? 'yes' : m.pointing === false ? false : null;
    function so(k, v) { return str(src[k]) || (v == null ? 'unknown' : ''); }
    return {
      name: str(m.name) || (i != null ? '模型 ' + (i + 1) : ''), model: str(m.model),
      alive: m.alive === true ? true : m.alive === false ? false : null,
      tools: triState(m.tools), vision: triState(m.vision), pointing: pointing,
      context: posNum(m.context), context_detected: posNum(m.context_detected),
      batch_images: posNum(m.batch_images), view_count: posNum(m.view_count),
      context_source: str(m.context_source), context_configured: posNum(m.context_configured),
      context_margin: typeof m.context_margin === 'number' && m.context_margin > 0 ? m.context_margin : 0,
      context_auto: m.context_auto !== false,
      // 版本 34：模型本身多大（自动认出来的太大时封了顶）、一次最多让它写多少、是不是因为在公司外面没在用
      context_full: posNum(m.context_full), context_capped: m.context_capped === true, context_known: posNum(m.context_known),
      max_output: posNum(m.max_output), outside: m.outside === true, outside_host: str(m.outside_host),
      source: { tools: so('tools', m.tools), vision: so('vision', m.vision), pointing: so('pointing', m.pointing) },
      probed_at: typeof m.probed_at === 'number' ? m.probed_at : null
    };
  }

  /** 整理 /api/capabilities 的返回（规格 7.5：models 按优先顺序；1.4 的老形状只有 model，也认）。认不出的输入返回 null。 */
  function normalizeCaps(d) {
    if (!d || typeof d !== 'object' || Array.isArray(d)) return null;
    var models = (Array.isArray(d.models) ? d.models : []).filter(function (m) { return m && typeof m === 'object'; })
      .map(function (m, i) { return normModel(m, i); });
    var model = normModel(d.model && typeof d.model === 'object' ? d.model : (d.models && d.models[0]) || {}, null);
    if (!models.length && d.model && typeof d.model === 'object') {
      var one = normModel(d.model, 0);
      if (!str(d.model.name)) one.name = '';
      if (one.alive == null) one.alive = true;
      models = [one];
    }
    var features = [], byId = {};
    (Array.isArray(d.features) ? d.features : []).forEach(function (f) {
      if (!f || typeof f !== 'object' || !f.id) return;
      var x = { id: str(f.id), name: str(f.name) || str(f.id), ok: f.ok !== false, unknown: !!f.unknown,
                reason_kind: str(f.reason_kind), reason: f.ok === false ? str(f.reason) : '',
                via: str(f.via), fallback: f.ok === false ? str(f.fallback) : '' };
      if (f.by_ocr === true) x.by_ocr = true;
      if (byId[x.id]) return;
      byId[x.id] = x;
      features.push(x);
    });
    return { models: models, model: model, features: features, byId: byId, embedding: normEmbedding(d.embedding) };
  }

  /** 取能力失败时：老后端（没有这个接口）→ {missing: true}；别的错误 → null（先不显示，下次再取）。 */
  function capsFromError(e) {
    if (e && (e.missing || e.status === 404 || e.status === 405)) return { missing: true };
    return null;
  }

  /** 某个功能现在能不能用。caps 是 normalizeCaps 的结果（或 {missing}），flags 是 /api/state 的 features。
   * 返回 {ok, unknown, reason, fallback, name}。什么都不知道时当作能用（老后端、还没取到）。 */
  function featureGate(caps, flags, id) {
    var f = caps && caps.byId ? caps.byId[id] : null;
    if (f) {
      var g = { ok: f.ok, unknown: f.unknown, reason: f.ok ? '' : f.reason, fallback: f.ok ? '' : f.fallback, name: f.name };
      if (f.by_ocr) g.by_ocr = true;       // 版本 33：模型看不了图，本机文字识别顶上
      return g;
    }
    if (!(caps && caps.missing) && flags && typeof flags === 'object' && flags[id] === false) {
      return { ok: false, unknown: false, reason: '', fallback: '', name: '' };
    }
    return { ok: true, unknown: false, reason: '', fallback: '', name: '' };
  }

  var CAP_SOURCE = { config: '配置里写的', probe: '检测到的' };

  function yesNo(v) { return v === true || (typeof v === 'string' && v) ? '是' : v === false ? '否' : '未知'; }

  /** 一项能力的来源 → 人话。 */
  function capSource(m, k) {
    var s = m && m.source ? m.source[k] : '';
    if (CAP_SOURCE[s]) return CAP_SOURCE[s];
    var v = m ? m[k] : null;
    if (v == null) return m && typeof m.probed_at === 'number' ? '没检测出来' : '还没检测';
    return '';
  }

  /** 检测到模型支持的上下文比现在设的大时，给一句提示；否则空串。m 是一个模型（端点）。 */
  function contextHint(m) {
    if (!m || typeof m !== 'object') return '';
    var c = m.context, d = m.context_detected, src = m.context_source;
    if (typeof c !== 'number' || !(c > 0)) return '';
    var hasD = typeof d === 'number' && d > 0;
    if (!src) {                       // 老后端不说来源：只在检测到的比设的大时提示
      return hasD && d > c ? '模型最多支持 ' + groupNum(d) + '，现在设的是 ' + groupNum(c) : '';
    }
    // 版本 22：上下文大小自动跟着模型服务走，这里说清楚这个数是哪来的
    var pct = m.context_margin > 0 ? Math.round(m.context_margin * 100) : 0;
    var margin = pct ? '；模型服务报过“装不下”，留了 ' + pct + '% 余量' : '';
    // 版本 34：自动认出来的数太大时先封个顶（每一步都要把整段上下文发过去，太大了又慢又贵）
    var full = typeof m.context_full === 'number' && m.context_full > c ? m.context_full : 0;
    if (m.context_capped && full) {
      return (src === 'known' ? '按模型名认出来这个模型的上下文是 ' : '模型服务报的上下文是 ') + groupNum(full) + '，现在按 ' + groupNum(c)
        + ' 用；想全用上，在 设置 → 模型 里这个模型的“上下文大小”填上' + margin;
    }
    if (src === 'known') return '模型服务没报上下文大小，按模型名认出来是 ' + groupNum(c) + margin;
    if (src === 'detected') return '上下文按模型服务报的大小算，现在是 ' + groupNum(c) + margin;
    if (src === 'error') return '模型服务报过“装不下”，上下文按它说的上限算，现在是 ' + groupNum(c) + (pct ? '（另留了 ' + pct + '% 余量）' : '');
    if (src === 'clamped') return '设置里写的是 ' + groupNum(m.context_configured || 0) + '，模型服务最多 ' + groupNum(hasD ? d : c) + '，按小的算' + margin;
    if (src === 'config') return hasD && d > c ? '按设置里写的 ' + groupNum(c) + ' 算（模型最多支持 ' + groupNum(d) + '）' : '';
    if (m.context_auto === false) return hasD && d > c ? '模型最多支持 ' + groupNum(d) + '，现在设的是 ' + groupNum(c) + '（自动适配已关）' : '';
    return '没问到这个模型的上下文大小，也认不出这个模型名，先按 ' + groupNum(c) + ' 算；知道它多大的话，在 设置 → 模型 里填上' + margin;
  }

  /** 上下文大小这个数是哪来的 → 短话（模型卡片、/状态 共用）。 */
  function contextFrom(src) {
    return { detected: '模型服务报的', error: '模型服务报“装不下”时说的上限', clamped: '模型服务的上限', config: '你填的',
      known: '按模型名认出来的', 'default': '没问到，先按这个数算' }[src] || '';
  }

  /** 设置 → 模型 里每个模型下面那一行（版本 34）：上下文多大、这个数哪来的、一次最多写多少、能不能看图。
   *  以前这一页只有地址和模型名，上下文大小要到别处的表格里找，用户说"没有显示上下文窗口大小"。m 是 normModel 的结果；没有返回空串。 */
  function modelFacts(m) {
    if (!m || typeof m !== 'object') return '';
    var parts = [];
    if (m.context) {
      var from = contextFrom(m.context_source);
      if (m.context_capped && m.context_full > m.context) {
        parts.push('上下文 ' + groupNum(m.context_full) + '（' + from + '），现在按 ' + groupNum(m.context) + ' 用');
      } else {
        parts.push('上下文 ' + groupNum(m.context) + (from ? '（' + from + '）' : ''));
      }
    } else {
      parts.push('上下文大小还不知道');
    }
    if (m.max_output) parts.push('一次最多写 ' + groupNum(m.max_output));
    parts.push('看图：' + (m.vision === true ? '能' : m.vision === false ? '不能' : '还没检测出来'));
    if (m.vision && m.batch_images) parts.push('每批最多 ' + m.batch_images + ' 张原图' +
      (m.view_count ? '，单份文件每次最多 ' + m.view_count + ' 张' : ''));
    return parts.join('  ·  ');
  }

  /** 新对话页要不要提醒"还没有添加模型"：不是演示模型，而且一个模型都没有。老后端不给 endpoints 时不提醒。 */
  function needsModel(info) {
    return !!info && typeof info === 'object' && !info.mock && Array.isArray(info.endpoints) && info.endpoints.length === 0;
  }

  /** 模型卡片上"上下文大小""一次最多写"两个框里填的字 → 要存的数。空着 = 自动（返回 null）；填得不对返回 { error }。 */
  function sizeField(text, label, min, max) {
    var t = str(text).replace(/[,，\s]/g, '');
    if (!t) return { value: null };
    var k = /^(\d+(?:\.\d+)?)([kKmM万])?$/.exec(t);
    if (!k) return { error: '“' + label + '”要填数字，比如 131072；空着就是自动。' };
    var n = Math.round(Number(k[1]) * ({ k: 1000, K: 1000, m: 1000000, M: 1000000, '万': 10000 }[k[2]] || 1));
    if (!(n >= min && n <= max)) return { error: '“' + label + '”要在 ' + groupNum(min) + ' 到 ' + groupNum(max) + ' 之间；空着就是自动。' };
    return { value: n };
  }

  /** /状态 里“上下文大小”那一行的字。w 是后端给的 {size, source, margin}。 */
  function windowText(w) {
    if (!w || typeof w.size !== 'number' || !(w.size > 0)) return '';
    var from = { detected: '模型服务报的', error: '模型服务报“装不下”时说的上限', clamped: '模型服务的上限',
      config: '设置里写的', known: '按模型名认出来的', 'default': '没问到，按设置里的' }[w.source] || '';
    var m = typeof w.margin === 'number' && w.margin > 0 ? '，留了 ' + Math.round(w.margin * 100) + '% 余量' : '';
    // 版本 34：模型本身比现在用的大（自动认出来的封了顶）时两个数都写
    if (w.capped === true && typeof w.full === 'number' && w.full > w.size) {
      return groupNum(w.size) + '（模型本身 ' + groupNum(w.full) + '，' + from + '；现在按 ' + groupNum(w.size) + ' 用' + m + '）';
    }
    return groupNum(w.size) + (from ? '（' + from + m + '）' : '');
  }

  /** 设置页"模型能力"表：每个模型一行。cells 的 value 是 是 / 否 / 未知，source 是来源。 */
  function modelRows(caps) {
    var list = caps && Array.isArray(caps.models) ? caps.models : [];
    return list.map(function (m) {
      return {
        name: m.name, model: m.model,
        alive: m.alive === true ? '在线' : m.alive === false ? '掉线' : '未知', aliveOk: m.alive,
        cells: ['tools', 'vision', 'pointing'].map(function (k) { return { id: k, value: yesNo(m[k]), source: capSource(m, k) }; }),
        context: m.context ? groupNum(m.context) : '未知',
        hint: contextHint(m)
      };
    });
  }

  /** 功能由哪个端点承担：不是排第一的那个时给"由 X 承担"，否则空串。 */
  function viaText(caps, f) {
    if (!f || !f.ok || !f.via) return '';
    var first = caps && caps.models && caps.models[0] ? caps.models[0].name : '';
    return f.via !== first ? '由 ' + f.via + ' 承担' : '';
  }

  /** 各功能的行（设置页和 /状态 卡片共用）：[{id, name, ok, unknown, text, fallback, via}]。不可用时 text 是后端的原话。 */
  function featureLines(caps) {
    if (!caps || !Array.isArray(caps.features)) return [];
    return caps.features.map(function (f) {
      return { id: f.id, name: f.name, ok: f.ok, unknown: f.ok && f.unknown, text: f.ok ? '' : (f.reason || f.name),
               fallback: f.ok ? '' : f.fallback, via: viaText(caps, f) };
    });
  }

  /* ---------------- 允许的网站名单 ---------------- */

  var DOMAIN_RE = /^[a-z0-9.-]{1,253}$/;

  /** 用户填的网站 → 域名。转小写、去空白和首尾的点；贴进来的是网址时只取域名（去掉协议、端口、路径）。
   * 返回 {ok, value, error}。 */
  function normalizeDomain(raw) {
    var s = str(raw).replace(/\s+/g, '').toLowerCase();
    var m = /^[a-z][a-z0-9+.-]*:\/\/([^\/?#]*)/.exec(s);
    if (m) s = m[1];
    else s = s.replace(/[\/?#].*$/, '');
    s = s.replace(/^[^@]*@/, '').replace(/:\d*$/, '').replace(/^\.+|\.+$/g, '');
    if (!s) return { ok: false, value: '', error: '填一个网站，例如 oa.example.com。' };
    if (!DOMAIN_RE.test(s) || /\.\./.test(s)) return { ok: false, value: s, error: '「' + clip(s, 40) + '」不像网站域名。只能有字母、数字、点和短横线，例如 oa.example.com。' };
    return { ok: true, value: s, error: '' };
  }

  /** 往名单里加一个。返回 {list, value, error}；list 是新数组（出错时是原样的拷贝）。 */
  function addDomain(list, raw) {
    var cur = (Array.isArray(list) ? list : []).map(str);
    var d = normalizeDomain(raw);
    if (!d.ok) return { list: cur, value: d.value, error: d.error };
    if (cur.indexOf(d.value) >= 0) return { list: cur, value: d.value, error: '「' + d.value + '」已经在名单里了。' };
    return { list: cur.concat([d.value]), value: d.value, error: '' };
  }

  /* ---------------- 操作网页 / 桌面的步骤文字 ---------------- */

  /** 事件里的 display → {kind, title, page, host, text}；不是浏览器或桌面的、没有标题的返回 null。 */
  function displayOf(x) {
    if (!x || typeof x !== 'object' || Array.isArray(x)) return null;
    var kind = x.kind === 'desktop' ? 'desktop' : x.kind === 'browser' ? 'browser' : x.kind === 'kb' ? 'kb' : x.kind === 'tool_load' ? 'tool_load' : '';
    var title = clip(x.title, 160);
    if (!kind || !title) return null;
    return { kind: kind, title: title, page: clip(x.page, 120), host: clip(x.host, 120), text: str(x.text) };
  }

  /** 新的 display 盖在旧的上面（结果里的页面标题可能变了）；新的没有的字段沿用旧的。 */
  function mergeDisplay(old, next) {
    // 安装技能的卡片有自己的一套字段（来源、每个技能、检查结果），原样留着，画的时候由 skillInstallOf 再整理
    if (next && next.kind === 'skill_install' && skillInstallOf(next)) return next;
    var n = displayOf(next);
    if (!n) return old || null;
    if (!old) return n;
    return { kind: n.kind, title: n.title || old.title, page: n.page || old.page, host: n.host || old.host, text: n.text || old.text };
  }

  /** 步骤行要显示的东西：有 display 时用它的标题和图标，没有时照旧用 toolInfo。
   * 返回 {verb, target, icon, where, hidden}；where 是"页面标题 · 域名"，展开后显示。 */
  function stepText(it) {
    it = it || {};
    if (it.tool === 'spawn_agent' && it.groups) {
      return { verb: it.itemList ? '分组分析' : '分组阅读',
        target: it.files + (it.itemList ? ' 条记录，分成 ' : ' 份附件，分成 ') + it.groups + ' 组' +
        (it.parallel ? '，同时最多读 ' + it.parallel + ' 组' : ''), icon: 'book', where: '', hidden: false };
    }
    var d = displayOf(it.display);
    if (d) {
      return { verb: d.title, target: '', icon: d.kind === 'desktop' ? 'monitor' : d.kind === 'kb' ? 'book' : d.kind === 'tool_load' ? 'tools' : 'globe',
               where: [d.page, d.host].filter(Boolean).join(' · '), hidden: false };
    }
    var info = toolInfo(it.tool, it.args, it.risk);
    return { verb: info.verb, target: info.target, icon: '', where: '', hidden: info.hidden };
  }

  function fileApprovalNote(it) {
    if (it.risk !== 'original' && it.risk !== 'overwrite') return '';
    if (it.tool === 'move_file') return '批准后会移动或重命名，原路径将发生变化。拒绝会保留原位置。';
    var effect = {
      write_docx: '会重写整份 Word 文档，原有排版和未包含在新正文中的内容可能丢失。',
      write_xlsx: '会替换整个 Excel 工作簿，未列出的工作表和公式不会保留。',
      excel_diff: '会用对账结果替换整个输出工作簿。请核对输出路径。',
      write_pptx: '会重写整份演示文稿。',
      write_file: '会用新内容替换整个文件。',
      edit_file: '会替换文件中指定的文字。',
      restore_file: '会用旧版本替换当前文件。'
    }[it.tool] || '会修改已有文件。';
    return '批准后' + effect + '修改前会保留旧版本。' +
      (it.risk === 'original' ? '本次批准仅生效一次。拒绝后原件不变，请通过成品卡确认是否已另存副本。' : '');
  }

  /** 批准卡片上"以后都允许"那个按钮：browser_open、web_fetch → 这个网站；浏览器其他动作、桌面、删除、保存技能 → 不给。 */
  function alwaysOption(it) {
    it = it || {};
    var d = displayOf(it.display);
    if (['delete', 'original', 'native_input', 'own_submit', 'pay'].indexOf(it.risk) >= 0 || it.tool === 'skill_save' || it.tool === 'skill_install') return null;
    if (it.hook) return null;                         // 钩子要求先问的：设成"以后都允许"也照样会问，所以不给这个按钮
    if (it.risk === 'read_outside' || it.risk === 'write_outside') return null;      // 想以后都直接读、直接存：改成「全放行」（卡片上有说明）
    if (it.tool === 'read_file' && it.risk === 'read') return { label: '以后允许工作区内读取', title: '仅跳过对工作区内读取文件的询问，可在设置里撤销。' };
    if (it.tool === 'browser_open' || it.tool === 'web_fetch') {
      var host = d && d.host ? d.host : '';
      if (!host) { var m = /^https?:\/\/([^\/?#:]+)/i.exec(str(parseArgs(it.args).url)); host = m ? m[1].toLowerCase() : ''; }
      return { label: '以后都允许这个网站', title: host ? '以后打开或读 ' + host + ' 不再询问。可以在 设置 → 操作网页 里删掉' : '以后打开这个网站不再询问' };
    }
    if (/^(browser|desktop)_/.test(str(it.tool)) || it.risk === 'submit' || it.risk === 'own_submit') return null;
    return { label: '以后都允许', title: '' };
  }

  function tokenFrom(search) {
    var m = /[?&]t=([^&#]*)/.exec(str(search));
    if (!m) return '';
    try { return decodeURIComponent(m[1]); } catch (e) { return m[1]; }
  }

  function apiUrl(path, params) {
    var q = [];
    Object.keys(params || {}).forEach(function (k) {
      var v = params[k];
      if (v === undefined || v === null || v === '') return;
      q.push(encodeURIComponent(k) + '=' + encodeURIComponent(v));
    });
    return path + (q.length ? (path.indexOf('?') >= 0 ? '&' : '?') + q.join('&') : '');
  }

  /* ---------------- 语音输入（纯函数） ---------------- */

  var VOICE_RATE = 16000;
  var SILENCE_PEAK = 0.008;   // 整段录音的峰值低于它（约 -42 dBFS）就当作没有声音

  /**
   * 重采样到 toRate。降采样时对每个输出点覆盖的输入区间取平均（相当于一个简单的低通，减少混叠），
   * 升采样时线性插值。输入、输出都是 [-1, 1] 的浮点样本。
   */
  function resample(input, fromRate, toRate) {
    var n = input ? input.length : 0;
    fromRate = +fromRate; toRate = +toRate;
    if (!n || !(fromRate > 0) || !(toRate > 0)) return new Float32Array(0);
    if (fromRate === toRate) return Float32Array.from ? Float32Array.from(input) : new Float32Array(input);
    var ratio = fromRate / toRate;
    var outLen = Math.max(1, Math.round(n / ratio));
    var out = new Float32Array(outLen);
    var i, k;
    if (ratio > 1) {
      for (i = 0; i < outLen; i++) {
        var a = i * ratio, b = Math.min(n, (i + 1) * ratio);
        var sum = 0, w = 0;
        var k0 = Math.floor(a);
        for (k = k0; k < b; k++) {
          var lo = Math.max(a, k), hi = Math.min(b, k + 1), part = hi - lo;
          if (part > 0) { sum += input[k] * part; w += part; }
        }
        out[i] = w > 0 ? sum / w : (k0 < n ? input[k0] : 0);
      }
    } else {
      for (i = 0; i < outLen; i++) {
        var x = i * ratio, j = Math.floor(x), f = x - j;
        var s0 = input[Math.min(j, n - 1)], s1 = input[Math.min(j + 1, n - 1)];
        out[i] = s0 + (s1 - s0) * f;
      }
    }
    return out;
  }

  /** 浮点样本 → 16 位 PCM 单声道 WAV（ArrayBuffer）。超出 [-1, 1] 的截断。 */
  function encodeWav(samples, sampleRate) {
    var n = samples ? samples.length : 0;
    var buf = new ArrayBuffer(44 + n * 2);
    var dv = new DataView(buf);
    function ascii(off, s) { for (var i = 0; i < s.length; i++) dv.setUint8(off + i, s.charCodeAt(i)); }
    ascii(0, 'RIFF');
    dv.setUint32(4, 36 + n * 2, true);
    ascii(8, 'WAVE');
    ascii(12, 'fmt ');
    dv.setUint32(16, 16, true);            // fmt 块长度
    dv.setUint16(20, 1, true);             // PCM
    dv.setUint16(22, 1, true);             // 单声道
    dv.setUint32(24, sampleRate, true);
    dv.setUint32(28, sampleRate * 2, true); // 每秒字节数
    dv.setUint16(32, 2, true);             // 每帧字节数
    dv.setUint16(34, 16, true);            // 位深
    ascii(36, 'data');
    dv.setUint32(40, n * 2, true);
    for (var i = 0; i < n; i++) {
      var s = samples[i];
      if (!(s === s)) s = 0;               // NaN
      s = s > 1 ? 1 : s < -1 ? -1 : s;
      dv.setInt16(44 + i * 2, s < 0 ? Math.round(s * 0x8000) : Math.round(s * 0x7fff), true);
    }
    return buf;
  }

  /** 把多段浮点样本接成一段，最多 maxLen 个。 */
  function concatSamples(chunks, maxLen) {
    var total = 0, i;
    for (i = 0; i < chunks.length; i++) total += chunks[i].length;
    if (maxLen >= 0 && total > maxLen) total = maxLen;
    var out = new Float32Array(total), off = 0;
    for (i = 0; i < chunks.length && off < total; i++) {
      var c = chunks[i];
      var take = Math.min(c.length, total - off);
      out.set(take === c.length ? c : c.subarray(0, take), off);
      off += take;
    }
    return out;
  }

  /**
   * 把文字插入到输入框的光标处（有选区时替换选区）。返回 {value, caret}。
   * 英文、数字和前后的英文、数字挨着时补一个空格；中文不加空格。
   */
  function insertAtCursor(value, start, end, text) {
    value = str(value); text = str(text);
    var len = value.length;
    function pos(x) { x = Number(x); return x === x && x >= 0 ? Math.min(Math.floor(x), len) : len; }
    var s = (start === null || start === undefined) ? len : pos(start);
    var e = (end === null || end === undefined) ? s : pos(end);
    if (e < s) { var t = s; s = e; e = t; }
    var before = value.slice(0, s), after = value.slice(e);
    var ins = text;
    if (ins && /[A-Za-z0-9]$/.test(before) && /^[A-Za-z0-9]/.test(ins)) ins = ' ' + ins;
    if (ins && /[A-Za-z0-9.,!?]$/.test(ins) && /^[A-Za-z0-9]/.test(after)) ins = ins + ' ';
    return { value: before + ins + after, caret: before.length + ins.length };
  }

  /** 录音时长：5 → "0:05"，83 → "1:23"。 */
  function formatDuration(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    var m = Math.floor(sec / 60), s = sec % 60;
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  /** 音量（均方根）→ 0..1 的指示条长度：-60 dB 以下为 0，-10 dB 以上为 1。 */
  function meterLevel(rms) {
    rms = Number(rms) || 0;
    if (rms <= 0) return 0;
    var db = 20 * Math.log(rms) / Math.LN10;
    return Math.max(0, Math.min(1, (db + 60) / 50));
  }

  /** 浏览器的麦克风错误名 → 错误种类。 */
  function micErrorKind(name) {
    switch (str(name)) {
      case 'NotAllowedError': case 'PermissionDeniedError': case 'SecurityError': return 'denied';
      case 'NotFoundError': case 'DevicesNotFoundError': case 'OverconstrainedError': return 'no-device';
      case 'NotReadableError': case 'TrackStartError': case 'AbortError': return 'busy';
      default: return 'mic-failed';
    }
  }

  /** 识别接口的 HTTP 状态码 → 错误种类。0 表示请求没有到达 Agent 程序。 */
  function httpErrorKind(status) {
    status = Number(status) || 0;
    if (status === 409) return 'not-configured';
    if (status === 400 || status === 413 || status === 415) return 'bad-audio';
    if (status === 502 || status === 503 || status === 504) return 'unavailable';
    if (status === 403) return 'forbidden';
    if (status === 0) return 'offline';
    return 'failed';
  }

  var VOICE_ERRORS = {
    'unsupported': '这个浏览器不能录音。请用最新版的 Chrome、Edge 或 Safari 打开。',
    'denied': '没有麦克风权限。请点浏览器地址栏旁边的麦克风或锁形图标，允许使用麦克风，再点一次麦克风按钮。如果已经允许还不行，到系统设置的“隐私”里允许浏览器使用麦克风。',
    'no-device': '没有找到麦克风。请接上麦克风或耳机，再试一次。',
    'busy': '麦克风被别的程序占用了，或者暂时打不开。关掉正在用麦克风的会议软件后再试。',
    'mic-failed': '打不开麦克风，请再试一次。',
    'silent': '没有听到声音。请检查麦克风是否静音、是否选对了输入设备，然后再试一次。',
    'not-configured': '语音识别还没有设置好。',
    'unavailable': '识别服务暂时连不上。请稍后再试；一直不行请联系管理员。',
    'timeout': '识别太久没有结果，已经放弃。请稍后再试，或者说短一点。',
    'empty': '没有识别出文字。请离麦克风近一点、说慢一点，再试一次。',
    'bad-audio': '这段录音没法识别。',
    'forbidden': '没有权限。请用启动时打印的地址重新打开。',
    'offline': '连不上 Agent 程序。它可能已经关闭，请重新运行启动脚本。',
    'failed': '识别没有成功，请再试一次。'
  };

  /**
   * 错误种类 → 给用户看的提示。detail 是服务端给的中文说明，在“没设置好”“录音不合法”时更具体，优先用它。
   * 返回 {text, settings}；settings 为 true 时提示里带“去设置”按钮。
   */
  function voiceError(kind, detail) {
    var base = VOICE_ERRORS[kind] || VOICE_ERRORS.failed;
    var d = str(detail).trim();
    var text = base;
    if (d && (kind === 'not-configured' || kind === 'bad-audio')) text = d;
    return { text: text, settings: kind === 'not-configured' };
  }

  /** Ctrl+Shift+M 或 ⌘+Shift+M。 */
  function isVoiceShortcut(e) {
    if (!e || !e.shiftKey || e.altKey || !(e.ctrlKey || e.metaKey)) return false;
    return e.code === 'KeyM' || e.key === 'm' || e.key === 'M';
  }

  /** 快捷键一览里的每一行。mac 上把 Ctrl 写成 ⌘。 */
  function shortcutList(mac) {
    var mod = mac ? '⌘' : 'Ctrl';
    return [
      { keys: [mod, 'K'], does: '查找和跳转：搜对话、切换文件夹、打开页面' },
      { keys: [mod, 'Shift', 'O'], does: '开一个新对话' },
      { keys: ['Shift', 'Esc'], does: '把光标放回输入框' },
      { keys: [mod, 'Enter'], does: '批准眼前这一步；暂停时是继续（输入框要空着。删除、付款、改原文件、替你提交只能用鼠标点）' },
      { keys: ['Esc'], does: '关掉弹出来的东西；光标在输入框里、正在做事时是停止' },
      { keys: [mod, 'Shift', 'S'], does: '收起或展开左边的侧栏' },
      { keys: [mod, 'Shift', 'M'], does: '语音输入' },
      { keys: ['Enter'], does: '发送；Shift + Enter 换行' },
      { keys: ['/'], does: '在输入框里打斜杠：指令列表；@ 引用工作区文件' },
      { keys: [mod, '/'], does: '打开这张表' }
    ];
  }

  /** 这个按键是不是某个全局快捷键。返回名字，不是返回 ''。纯函数，测试直接调。 */
  function shortcutOf(e) {
    if (!e || e.isComposing || e.keyCode === 229) return '';
    var mod = (e.ctrlKey || e.metaKey) && !e.altKey;
    var key = e.key || '', code = e.code || '';
    if (key === 'Escape' && e.shiftKey && !mod && !e.altKey) return 'focus';
    if (!mod) return '';
    if (e.shiftKey) {
      if (code === 'KeyO' || key === 'O' || key === 'o') return 'new';
      if (code === 'KeyS' || key === 'S' || key === 's') return 'side';
      return '';
    }
    if (key === 'Enter') return 'approve';
    if (key === '/' || code === 'Slash') return 'keys';
    return '';
  }

  /** 这几类动作不能用键盘批准，要人看清卡片、用鼠标点：删除、付款、改你的原文件、替你提交、往别的程序里打字。 */
  var HAND_ONLY = ['delete', 'pay', 'original', 'own_submit', 'native_input'];

  /**
   * 眼前唯一一步在等批准、并且可以用键盘（Ctrl + Enter）批准的动作。
   * 没有、不止一个、正在提交、或者属于 HAND_ONLY、装技能存技能：返回 null。
   */
  function soleApproval(v, busy) {
    if (!v || !v.items) return null;
    var waiting = v.items.filter(function (it) { return it.kind === 'tool' && it.state === 'awaiting' && it.actionId; });
    if (waiting.length !== 1) return null;
    var it = waiting[0];
    if (HAND_ONLY.indexOf(it.risk) >= 0 || it.tool === 'skill_save' || it.tool === 'skill_install') return null;
    return (busy && busy[it.actionId]) ? null : it;
  }


  /** 内核名 → 显示文字。 */
  function kernelLabel(name) {
    if (name === 'langgraph') return 'LangChain / LangGraph';
    if (name === 'builtin' || !name) return '过渡内核';
    return str(name);
  }

  /* ---------------- 记忆、搜索、技能（纯函数） ---------------- */

  var ORIGIN_LABEL = { user: '你添加的', chat: '对话中记下', review: '自动整理' };
  var TARGET_LABEL = { user: '关于我', workspace: '这个文件夹', profile: '画像' };
  var MISSING_API = '这个功能需要新版 Agent 程序。请关掉 Agent 程序，重新运行启动脚本后再试。';

  /** 记忆的来源 → 给人看的说法。 */
  function originLabel(origin) { return ORIGIN_LABEL[origin] || ORIGIN_LABEL.user; }
  function targetLabel(t) { return TARGET_LABEL[t] || TARGET_LABEL.user; }

  /** 任务时间线里一条记忆提示的文字。item 或事件 payload 都可以：{op, origin, text}。 */
  function memoryNoteText(p) {
    p = p || {};
    // 画像（版本 27）：不是用户说的，是从对话里看出来的——换一套说法，别让人以为是自己讲过的话被记下了
    if (p.target === 'profile') {
      return (p.op === 'replace' ? '画像 · 改了一条推断：' : p.op === 'remove' ? '画像 · 去掉了一条推断：' : '画像 · 从这段对话里看出来：') + str(p.text);
    }
    var verb = p.op === 'replace' ? '更新了记忆：' : p.op === 'remove' ? '删掉了一条记忆：' : '记住了：';
    return (p.origin === 'review' ? '自动整理 · ' : '') + verb + str(p.text);
  }

  /** 用量 → "已用 41%"；没有用量时返回空串（界面就不显示）。 */
  function usageText(u) {
    if (!u || typeof u !== 'object') return '';
    var pct = Number(u.pct);
    if (!(pct === pct) && Number(u.budget) > 0 && Number(u.used) >= 0) pct = Math.round(Number(u.used) * 100 / Number(u.budget));
    if (!(pct === pct) || pct < 0) return '';
    pct = Math.round(pct);
    return pct >= 100 ? '已满' : '已用 ' + pct + '%';
  }

  /** 用量条的宽度（0–100）。 */
  function usagePct(u) {
    if (!u || typeof u !== 'object') return 0;
    var pct = Number(u.pct);
    if (!(pct === pct) && Number(u.budget) > 0) pct = Number(u.used) * 100 / Number(u.budget);
    return pct === pct ? Math.max(0, Math.min(100, Math.round(pct))) : 0;
  }

  /** 日期：秒数或 "2026-11-18" 都行。今年的不写年份。 */
  function shortDate(x, nowMs) {
    var d = null;
    if (typeof x === 'number' && x > 0) d = new Date(x * 1000);
    else if (typeof x === 'string') {
      var m = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(x.trim());
      if (m) d = new Date(+m[1], +m[2] - 1, +m[3]);
      else return x.trim();
    }
    if (!d || isNaN(d.getTime())) return '';
    var now = new Date(nowMs || Date.now());
    if (d.toDateString() === now.toDateString()) return '今天';
    if (d.toDateString() === new Date(now.getTime() - 86400000).toDateString()) return '昨天';
    var md = (d.getMonth() + 1) + '月' + d.getDate() + '日';
    return d.getFullYear() === now.getFullYear() ? md : d.getFullYear() + '年' + md;
  }

  function normEntry(m, target) {
    var origin = m.origin;
    if (!ORIGIN_LABEL[origin]) origin = /^s_/.test(str(m.source)) ? 'chat' : 'user';
    var sid = m.session_id || (origin === 'chat' && /^s_/.test(str(m.source)) ? m.source : null);
    return { id: str(m.id), target: target, text: str(m.text), origin: origin, session_id: sid ? str(sid) : null,
             created: Number(m.created) || 0, updated: Number(m.updated) || Number(m.created) || 0 };
  }

  function normUsage(u) {
    return u && typeof u === 'object' && (u.pct != null || u.budget != null) ? u : null;
  }

  /**
   * GET /api/memories 的返回 → {user, workspace, usage:{user, workspace}, settings, legacy}。
   * 兼容旧格式：直接是一个列表，条目没有 target，按 workspace_id 有没有值来分。
   */
  function normalizeMemories(d, wsId) {
    var legacy = Array.isArray(d);
    var list = legacy ? d : (d && Array.isArray(d.memories) ? d.memories : []);
    var out = { user: [], workspace: [], profile: [], usage: { user: null, workspace: null, profile: null }, settings: null, legacy: legacy };
    list.forEach(function (m) {
      if (!m || typeof m !== 'object' || m.id == null) return;
      var t = m.target === 'user' || m.target === 'workspace' || m.target === 'profile' ? m.target : (m.workspace_id ? 'workspace' : 'user');
      if (t === 'workspace' && m.workspace_id && wsId && m.workspace_id !== wsId) return;
      out[t].push(normEntry(m, t));
    });
    out.user.sort(function (a, b) { return a.created - b.created; });
    out.workspace.sort(function (a, b) { return a.created - b.created; });
    out.profile.sort(function (a, b) { return a.created - b.created; });
    if (!legacy && d && d.usage && typeof d.usage === 'object') {
      out.usage.user = normUsage(d.usage.user);
      out.usage.workspace = normUsage(d.usage.workspace);
      out.usage.profile = d.usage.profile ? normUsage(d.usage.profile) : null;
    }
    if (!legacy && d && d.settings && typeof d.settings === 'object') {
      // profile：画像开没开。老后端没有这个字段时是 null（界面就不画这一栏）
      out.settings = { enabled: d.settings.enabled !== false, auto: d.settings.auto !== false,
                       profile: typeof d.settings.profile === 'boolean' ? d.settings.profile : null };
    }
    return out;
  }

  var OP_LABEL = { add: '添加', replace: '修改', remove: '删除' };

  /** "最近的改动"里的一行。 */
  function describeLog(r) {
    r = r || {};
    var op = OP_LABEL[r.op] ? r.op : 'add';
    return {
      id: r.id, op: op, opLabel: OP_LABEL[op], target: targetLabel(r.target || (r.workspace_id ? 'workspace' : 'user')),
      text: str(op === 'remove' ? (r.before || r.after) : (r.after || r.before)),
      before: op === 'replace' ? str(r.before) : '',
      origin: originLabel(r.origin), ts: Number(r.ts) || 0, undone: !!r.undone, session_id: r.session_id || null
    };
  }

  function normalizeLog(d) {
    var list = Array.isArray(d) ? d : (d && Array.isArray(d.log) ? d.log : []);
    return list.filter(function (r) { return r && typeof r === 'object' && r.id != null; }).map(describeLog);
  }

  /** GET /api/skills → [{name, description, source}]；没有 source 的当内置。"我的"排在前面。 */
  function normalizeSkills(d) {
    var list = Array.isArray(d) ? d : (d && Array.isArray(d.skills) ? d.skills : []);
    var out = [];
    list.forEach(function (s) {
      if (!s || typeof s !== 'object' || !s.name) return;
      // 第 5.4 节：公司共享目录里的技能 source 是 shared
      // origin：从外面装进来的技能的来源（github.com/owner/repo 或电脑上的路径）；自己存的和内置的是空的
      out.push({ name: str(s.name), description: str(s.description), source: s.source === 'user' ? 'user' : s.source === 'shared' ? 'shared' : 'builtin',
                 origin: s.source === 'user' ? str(s.origin) : '',
                 // 版本 27：自己学的、能不能改、用过几次、上次什么时候、是不是很久没用、钉住没有
                 learned: !!s.learned, editable: !!s.editable, useCount: Number(s.use_count) || 0,
                 lastUsed: Number(s.last_used) || 0, stale: !!s.stale, pinned: !!s.pinned });
    });
    var rank = { user: 0, shared: 1, builtin: 2 };
    return out.map(function (x, i) { return { x: x, i: i }; }).sort(function (a, b) { return rank[a.x.source] - rank[b.x.source] || a.i - b.i; }).map(function (o) { return o.x; });
  }

  /** 搜索框里的文字 → 查询词（去掉首尾空白，内部空白压成一个）。 */
  function searchQuery(raw) { return str(raw).replace(/\s+/g, ' ').trim().slice(0, 200); }

  var ROLE_LABEL = { user: '你', '用户': '你', assistant: 'Agent', '助手': 'Agent' };

  /** GET /api/search → {hits:[{session_id, title, date, matches:[{seq, role, snippet}]}], note}。 */
  function normalizeHits(d) {
    var list = Array.isArray(d) ? d : (d && Array.isArray(d.hits) ? d.hits : []);
    var hits = [], seen = {};
    list.forEach(function (x) {
      if (!x || typeof x !== 'object' || !x.session_id || seen[x.session_id]) return;
      seen[x.session_id] = true;
      var ms = (Array.isArray(x.matches) ? x.matches : []).filter(function (m) { return m && typeof m === 'object' && m.snippet; })
        .map(function (m) {
          return { seq: m.seq, role: ROLE_LABEL[m.role] || '', snippet: str(m.snippet).replace(/\s+/g, ' ').trim() };
        });
      hits.push({ session_id: str(x.session_id), title: str(x.title) || '未命名对话', date: x.date || x.updated || '', matches: ms });
    });
    return { hits: hits, note: d && !Array.isArray(d) && d.note ? str(d.note) : '' };
  }

  /** 侧栏搜索结果上方的那一句话。st：{q, loading, error, hits}。 */
  function searchStatusText(st) {
    st = st || {};
    var n = Array.isArray(st.hits) ? st.hits.length : 0;
    if (st.loading && !n) return '正在查找…';
    if (st.error) return str(st.error);
    if (!n) return '没有找到包含“' + clip(st.q, 20) + '”的对话。换个说法试试。';
    return '找到 ' + n + ' 个对话' + (st.loading ? '，正在更新…' : '');
  }

  /** 把文字按查询词切成 [{t, hit}]，界面把 hit 的部分标出来。不区分大小写。 */
  function highlightParts(text, query) {
    text = str(text);
    var terms = searchQuery(query).toLowerCase().split(' ').filter(Boolean).slice(0, 8);
    if (!text || !terms.length) return text ? [{ t: text, hit: false }] : [];
    var low = text.toLowerCase(), ranges = [];
    terms.forEach(function (w) {
      var i = 0;
      while ((i = low.indexOf(w, i)) >= 0 && ranges.length < 200) { ranges.push([i, i + w.length]); i += w.length; }
    });
    if (!ranges.length) return [{ t: text, hit: false }];
    ranges.sort(function (a, b) { return a[0] - b[0] || b[1] - a[1]; });
    var merged = [];
    ranges.forEach(function (r) {
      var last = merged[merged.length - 1];
      if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
      else merged.push([r[0], r[1]]);
    });
    var parts = [], pos = 0;
    merged.forEach(function (r) {
      if (r[0] > pos) parts.push({ t: text.slice(pos, r[0]), hit: false });
      parts.push({ t: text.slice(r[0], r[1]), hit: true });
      pos = r[1];
    });
    if (pos < text.length) parts.push({ t: text.slice(pos), hit: false });
    return parts;
  }

  /** 接口出错 → 给人看的一句话。老版本程序没有新接口时（404 没有这个接口、405）给统一的说明。 */
  function apiErrorMessage(status, data) {
    var err = data && typeof data === 'object' && data.error ? str(data.error) : '';
    if (status === 405 || (status === 404 && err === '没有这个接口')) return MISSING_API;
    if (err) return err;
    if (status === 403) return '没有权限。请用启动时打印的地址重新打开。';
    if (status === 404) return '找不到要的东西，可能已经被删除。';
    return '操作没有成功（' + status + '）。';
  }

  /** 从 Content-Disposition 里取文件名（支持 filename*=UTF-8''…）。取不到时用 fallback。 */
  function dispositionName(header, fallback) {
    var h = str(header), name = '';
    var m = /filename\*\s*=\s*(?:UTF-8|utf-8)?''([^;]+)/.exec(h);
    if (m) { try { name = decodeURIComponent(m[1].trim().replace(/^"|"$/g, '')); } catch (e) { name = ''; } }
    if (!name) { m = /filename\s*=\s*"([^"]*)"|filename\s*=\s*([^;]+)/.exec(h); if (m) name = (m[1] != null ? m[1] : m[2]).trim(); }
    name = name.replace(/[\\\/:*?"<>|\u0000-\u001f]+/g, '_').trim();
    return name || str(fallback) || '对话记录.md';
  }

  /** 导出对话记录的地址。和 /api/file 的下载链接一样，令牌放在查询参数 t 里。 */
  function exportUrl(sid, token) {
    return apiUrl('/api/sessions/' + encodeURIComponent(str(sid)) + '/export', { t: token });
  }

  /* ---------------- 聊天界面：步骤折叠、附件、文件夹（纯函数） ---------------- */

  var STEP_ERR = { failed: true, unknown: true };
  var STEP_LIVE = { running: true, planned: true, approved: true };

  /** 一个工具条目算不算"一步"：等批准的单独显示成卡片；计划、提问这类不显示的工具不算（出错时例外）。 */
  function isStep(it) {
    if (!it || it.kind !== 'tool' || it.state === 'awaiting') return false;
    return !toolInfo(it.tool, it.args, it.risk).hidden || it.state === 'failed';
  }

  /**
   * 一轮的进度 → 折叠后的那一行（docs/进度和排队.md）。
   * opts.live：这一轮是最后一轮，而且对话还在运行；opts.waiting：'approval' 或 'question'，这一轮停在等你确认；
   * opts.writing：正在往外写回答；opts.turn：{t0, active, runSince}，这一轮用了多久（reduceEvent 记的）。
   * 返回 {text, note, running, failed, count, waiting, current, secs, since}：
   *   还在做：since 是"从哪一刻起算"（秒，now - since 就是已经用的时间），界面每秒更新；secs 是 null。
   *   停下了：secs 是这一轮一共做了多少秒（没有计时数据时退回"第一步开始到最后一步结束"）。
   */
  function addScanPages(it, s) {
    if (!s || typeof s.path !== 'string' || !s.path || typeof s.version !== 'string' || !s.version ||
        !Array.isArray(s.pages) || !Number.isSafeInteger(s.total) || s.total < 1) return;
    var pages = s.pages.filter(function (n) { return Number.isSafeInteger(n) && n > 0 && n <= s.total; });
    if (!pages.length) return;
    var rows = it.scanPages || (it.scanPages = Object.create(null));
    var r = rows[s.path];
    if (!r || r.version !== s.version || r.total !== s.total) {
      r = rows[s.path] = { version: s.version, total: s.total, seen: Object.create(null), count: 0, first: s.total, last: 0 };
    }
    pages.forEach(function (n) {
      if (r.seen[n]) return;
      r.seen[n] = 1;
      r.count++;
      r.first = Math.min(r.first, n);
      r.last = Math.max(r.last, n);
    });
  }

  function foldSteps(steps, opts) {
    opts = opts || {};
    var list = (steps || []).filter(isStep);
    var n = list.length, failed = 0, cur = null, looped = 0;
    list.forEach(function (s) {
      // 被拦下的重复调用（第 3.8 节）不算出错，单独说
      if (s.looped) looped++;
      else if (STEP_ERR[s.state]) failed++;
      if (STEP_LIVE[s.state]) cur = s;
    });
    var running = !!opts.live;
    var waiting = opts.waiting === 'approval' || opts.waiting === 'question' || opts.waiting === 'human' ? opts.waiting : '';
    var text, note = '';
    if (running) {
      if (cur) {
        var info = cur.groups ? stepText(cur) : toolInfo(cur.tool, cur.args, cur.risk);
        text = '正在：' + info.verb + (info.target ? ' ' + info.target : '') + '…' + (cur.progress ? '（' + cur.progress + '）' : '');
      } else {
        text = (n ? '做了 ' + n + ' 步，' : '') + (opts.writing ? '正在写回答…'
          : opts.reconnecting ? '正在等模型恢复…' : n ? '正在想下一步…' : '正在想…');
      }
      if (failed) note = '有 ' + failed + ' 步出错';
    } else {
      text = n ? '做了 ' + n + ' 步' + (failed ? '，其中 ' + failed + ' 步出错' : '') + (looped ? '，拦下 ' + looped + ' 次重复的调用' : '') : '';
      if (waiting) text += (text ? '，' : '') + (waiting === 'approval' ? '等你批准' : waiting === 'human' ? (opts.waitText || '等你完成人机验证') : '等你回答');
    }
    var t = opts.turn && typeof opts.turn === 'object' ? opts.turn : null;
    var secs = null, since = null;
    if (t && (t.active > 0 || t.runSince != null)) {
      if (running && t.runSince != null) since = t.runSince - (t.active || 0);
      else secs = t.active || 0;
    } else if (!running) {
      // 老的记录里没有计时：第一步开始到最后一步结束
      var t0 = 0, t1 = 0;
      list.forEach(function (s) {
        if (s.startedAt && (!t0 || s.startedAt < t0)) t0 = s.startedAt;
        if (s.endedAt && s.endedAt > t1) t1 = s.endedAt;
      });
      secs = t0 && t1 >= t0 ? t1 - t0 : null;
    }
    var records = cur && cur.scanPages;
    var scans = records ? Object.keys(records).map(function (path) {
      // 普通阅读与逐页笔记可以出现在同一份 PDF 中。只有从第 1 页连续记到这里才画进度条。
      var r = records[path], prefix = r.count === r.last;
      var label = '已存 ' + r.count + ' 页笔记';
      if (prefix) label = '逐页笔记 ' + r.count + ' / ' + r.total + ' 页';
      else if (r.last - r.first + 1 === r.count) label = '第 ' + r.first + (r.first === r.last ? '' : '–' + r.last) + ' 页笔记';
      return { path: path, count: r.count, total: r.total, prefix: prefix, label: label };
    }) : [];
    return { text: text, note: note, running: running, failed: failed, looped: looped, count: n, waiting: waiting, scans: scans,
             current: running && cur ? cur.key : null, secs: secs, since: since };
  }

  /** 一步用了多久：做完的给秒数；还在做的给"从哪一刻起算"；没有开始时间的是 null。 */
  function stepTiming(it) {
    it = it || {};
    var a = Number(it.startedAt) || 0, b = Number(it.endedAt) || 0;
    if (!a) return null;
    if (b >= a) return { secs: b - a, since: null };
    return it.state === 'running' ? { secs: null, since: a } : null;
  }

  /**
   * 时间线条目 → 显示用的列表。用户的一句话开始新的一轮；一轮的进度收成一行，紧跟在那句话后面
   * （还没有任何步骤、正在想的时候就有这一行）；等批准、提问卡片照常单独显示，不折进去；
   * 这一轮做出来的文件收成文件卡片，放在这一轮最后。
   * 返回 [{type:'item', key, item} | {type:'steps', key, steps, fold} | {type:'files', key, files}]。
   */
  function groupTimeline(items, status, reconnecting) {
    items = Array.isArray(items) ? items : [];
    var out = [], turn = null;
    function begin(key, info) {
      turn = { key: key, group: null, files: [], waiting: '', info: info || null, writing: false, at: out.length };
    }
    function group() {
      if (!turn.group) {
        turn.group = { type: 'steps', key: 'g' + turn.key, steps: [], fold: null };
        out.splice(turn.at, 0, turn.group);          // 紧跟在这一轮的那句话后面
      }
      return turn.group;
    }
    function close(last) {
      if (!turn) return;
      var live = !!last && status === 'running';
      // 没有步骤的一轮：正在做、或者有计时，也显示这一行（"正在想… 3 秒" / "用了 6 秒"）
      if (!turn.group && (live || (turn.info && turn.info.active >= 1))) group();
      if (turn.group) {
        turn.group.fold = foldSteps(turn.group.steps, { live: live, waiting: turn.waiting, waitText: turn.waitText,
          writing: turn.writing, reconnecting: live && reconnecting, turn: turn.info });
        // 停下了、没有步骤、也没有可说的：不占地方
        var f = turn.group.fold;
        if (!f.running && !f.count && !f.text && !(f.secs >= 1)) out.splice(out.indexOf(turn.group), 1);
      }
      if (turn.files.length) {
        var byPath = {}, order = [];
        turn.files.forEach(function (f) {
          var cur = byPath[f.path];
          if (!cur) { order.push(f.path); byPath[f.path] = f; }
          else if ((f.version || 1) >= (cur.version || 1)) byPath[f.path] = f;
        });
        out.push({ type: 'files', key: 'f' + turn.key, files: order.map(function (p) { return byPath[p]; }) });
      }
    }
    items.forEach(function (it) {
      if (!it) return;
      if (it.kind === 'user' && it.steer && turn) {
        // 插话不另起一轮：这句话就放在它插进来的地方，前后的步骤还是同一轮、同一行进度
        out.push({ type: 'item', key: it.key, item: it });
        return;
      }
      if (it.kind === 'user') {
        close(false);
        out.push({ type: 'item', key: it.key, item: it });
        begin(it.key, it.turn);
        return;
      }
      if (!turn) begin('start', null);
      if (isStep(it)) { group().steps.push(it); return; }
      if (it.kind === 'tool' && it.state !== 'awaiting') return;     // 不显示的工具（计划、提问）
      if (it.kind === 'tool') turn.waiting = 'approval';
      if (it.kind === 'question' && !it.answered && status === 'waiting_input' && !turn.waiting) {
        turn.waiting = it.hc ? 'human' : 'question';
        if (it.hc) turn.waitText = handoffWords(it).wait;
      }
      if (it.kind === 'artifact') { if (it.path) turn.files.push(it); return; }
      if (it.kind === 'assistant') turn.writing = !!it.streaming;
      out.push({ type: 'item', key: it.key, item: it });
    });
    close(true);
    return out;
  }

  /** 附件列表的归一化：接受路径字符串或 {path, name, size}，去重，去掉空的。 */
  function normalizeFiles(list) {
    var out = [], seen = {};
    (Array.isArray(list) ? list : []).forEach(function (f) {
      var obj = f && typeof f === 'object' ? f : null;
      var p = typeof f === 'string' ? f : obj ? str(obj.path) : '';
      p = p.replace(/\\/g, '/').trim();
      if (!p || seen[p]) return;
      seen[p] = true;
      var size = obj && obj.size != null && obj.size !== '' && !isNaN(obj.size) ? Number(obj.size) : null;
      out.push({ path: p, name: (obj && obj.name ? str(obj.name) : '') || fileName(p), size: size });
    });
    return out;
  }

  /** 输入框上方的附件（上传中、传好了、失败）→ 能发出去的路径和还没好的个数。 */
  function attachState(list) {
    var r = { paths: [], uploading: 0, failed: 0 };
    (Array.isArray(list) ? list : []).forEach(function (a) {
      if (!a) return;
      if (a.state === 'done' && a.path) { if (r.paths.indexOf(a.path) < 0) r.paths.push(a.path); }
      else if (a.state === 'error') r.failed++;
      else r.uploading++;
    });
    return r;
  }

  /** 发送按钮现在是"发送"还是"停止"：输入框里有东西就是发送（运行中可以随时补充要求）；空着且正在做事时是停止。 */
  function sendMode(status, hasContent) {
    if (hasContent) return 'send';
    return status === 'running' || status === 'waiting_approval' ? 'stop' : 'send';
  }

  /** 默认空间的编号。旧版后端没有这个字段时返回 null，界面退回"先选文件夹"的流程。 */
  function defaultWorkspaceId(info, workspaces) {
    var list = Array.isArray(workspaces) ? workspaces : [];
    var id = info && info.default_workspace_id;
    if (id != null && id !== '' && list.some(function (w) { return w && w.id === id; })) return id;
    for (var i = 0; i < list.length; i++) if (list[i] && list[i].is_default) return list[i].id;
    return null;
  }

  /** 打开时落在哪个空间：有默认空间就用它；旧版后端用上次用过的，没有就用第一个。 */
  function startWorkspace(info, workspaces, saved) {
    var list = Array.isArray(workspaces) ? workspaces : [];
    var def = defaultWorkspaceId(info, list);
    if (def != null) return def;
    if (saved && list.some(function (w) { return w && w.id === saved; })) return saved;
    return list[0] ? list[0].id : null;
  }

  /** 侧栏"文件夹"小节：不含默认空间，按名字排，标出当前的。 */
  function folderList(workspaces, defaultId, currentId) {
    var list = (Array.isArray(workspaces) ? workspaces : []).filter(function (w) {
      return w && w.id != null && w.id !== defaultId && !(defaultId == null ? false : w.is_default);
    });
    list = list.map(function (w) {
      return { id: w.id, name: str(w.name) || fileName(w.path) || '文件夹', path: str(w.path), current: w.id === currentId };
    });
    list.sort(function (a, b) {
      var c = a.name.localeCompare(b.name, 'zh-Hans-CN');
      return c || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
    });
    return list;
  }

  /** 新对话页下面那一行建议：每个岗位轮流取一条，最多 n 条。 */
  function pickSuggestions(groups, n) {
    var out = [];
    n = n || 4;
    groups = Array.isArray(groups) ? groups : [];
    for (var round = 0; out.length < n; round++) {
      var any = false;
      for (var g = 0; g < groups.length && out.length < n; g++) {
        var it = groups[g] && groups[g].items && groups[g].items[round];
        if (it) { out.push(it); any = true; }
      }
      if (!any) break;
    }
    return out;
  }

  /** 拖进窗口的是不是文件（拖一段文字、一个链接时不提示）。 */
  function isFileDrag(dt) {
    if (!dt || !dt.types) return false;
    var t = dt.types;
    for (var i = 0; i < t.length; i++) if (t[i] === 'Files') return true;
    return typeof t.contains === 'function' ? !!t.contains('Files') : false;
  }

  var UPLOAD_MISSING = '这个版本的 Agent 程序还不能直接收文件。请更新程序，或者把文件放进一个文件夹，再用这个文件夹工作。';

  /** 上传出错 → 一句话。 */
  function uploadErrorText(status, data) {
    var err = data && typeof data === 'object' && data.error ? str(data.error) : '';
    if (status === 405 || (status === 404 && (!err || err === '没有这个接口'))) return UPLOAD_MISSING;
    if (status === 413) return err || '文件太大了，传不上去。';
    if (status === 404 && err === '没有这个工作区') return '这个文件夹已经不在列表里了，文件没有传上去。';
    return apiErrorMessage(status, data);
  }

  function uploadUrl(wsId, name) {
    return apiUrl('/api/upload', { workspace: wsId, name: name });
  }

  var IMAGE_TYPE = /^image\/(png|jpe?g|gif|webp|bmp)$/i;
  var MAX_IMAGES = 4, MAX_IMAGE_BYTES = 5 * 1024 * 1024;
  var MAX_FILES = 20;      // 和后端 check_files 一致

  /** 拖进来、粘贴进来、选出来的文件分两类：能给模型看的图片走原来的看图路径，其他的上传。 */
  function splitFiles(list) {
    var r = { images: [], others: [] };
    Array.prototype.forEach.call(list || [], function (f) {
      if (!f) return;
      if (IMAGE_TYPE.test(str(f.type))) r.images.push(f); else r.others.push(f);
    });
    return r;
  }

  /** 同一批扫描件保留原顺序和文件名。剪贴板图片不会因超限自动写进工作区。 */
  function attachmentPlan(list, imageCount, fileCount, source) {
    var parts = splitFiles(list);
    var mixed = parts.others.length > 0 && parts.images.length > 0;
    var bulk = imageCount + parts.images.length > MAX_IMAGES ||
      parts.images.some(function (f) { return f.size > MAX_IMAGE_BYTES; }) || (mixed && source !== 'paste');
    if (bulk) {
      if (source === 'paste') return { error: '一次可直接贴 4 张图片，每张最多 5 MB。更多图片请用「上传附件」批量选择。' };
      var selected = Array.prototype.filter.call(list, Boolean);
      parts = { images: [], others: selected,
        notice: selected.length + (mixed ? ' 份附件' : ' 张图片') + '按原顺序添加到工作区的「上传」文件夹，保留文件名。' };
    }
    if (fileCount + parts.others.length > MAX_FILES) {
      return { error: '一次最多带 20 个文件，这一批未添加。文件多时可用「＋ → 添加已有文件夹」。' };
    }
    return parts;
  }

  /** 上传上限（字节）。后端在 /api/state 里给了 upload_max_mb 就用它，否则按 50 MB。 */
  function uploadLimit(info) {
    var mb = Number(info && info.upload_max_mb);
    return (mb > 0 ? mb : 50) * 1024 * 1024;
  }

  /** 文件超过上传上限时的那句话。 */
  function tooBigText(name, limit) {
    var mb = Math.round(Number(limit) / 1048576 * 10) / 10;
    return '「' + (str(name) || '这个文件') + '」太大了，最多 ' + mb + ' MB。';
  }

  /** 比较两个文件夹路径：统一斜杠，去掉末尾的斜杠；Windows 盘符路径不分大小写。 */
  function samePath(a, b) {
    function norm(p) {
      p = str(p).trim().replace(/\\/g, '/');
      if (p.length > 1) p = p.replace(/\/+$/, '') || '/';
      return /^[a-z]:\//i.test(p) ? p.toLowerCase() : p;
    }
    var x = norm(a);
    return !!x && x === norm(b);
  }

  /** 要不要显示整屏的"先选一个文件夹"：只在旧版后端（没有默认空间）而且一个文件夹都没有时。 */
  function needsOnboard(workspaces, defaultId) {
    var n = Array.isArray(workspaces) ? workspaces.length : 0;
    return defaultId == null && n === 0;
  }

  /** 折叠的那一行的签名：内容不变就不重画（流式输出时每帧都会走到这里）。 */
  function stepsSig(entry, openMap) {
    openMap = openMap || {};
    var f = entry && entry.fold ? entry.fold : {};
    var parts = [f.text, f.note, f.running ? 1 : 0, f.failed, openMap[entry.key] ? 1 : 0,
                 f.since == null ? '' : Math.round(f.since), f.secs == null ? '' : Math.round(f.secs)];
    (entry && entry.steps || []).forEach(function (s) { parts.push(s.key + ':' + (s.v || 0) + ':' + s.state + ':' + (openMap[s.key] ? 1 : 0)); });
    return parts.join('|');
  }

  /** 文件卡片的签名。 */
  function filesSig(files) {
    return (files || []).map(function (f) { return f.path + '@' + (f.version || 1); }).join('|');
  }

  /* ---------------- 两种工作模式：CariAi 和 Hspace（docs/两种模式.md） ----------------
   * 两个模式的文字全部来自 /api/state 的 modes，界面不写死。老后端没有 modes：整理结果是空数组，界面一切照旧。
   */

  var MODE_IDS = { cariai: true, hspace: true };

  /** /api/state → [{id, name, tagline, prompt_line, placeholder}]。认不出、少于两个时返回 []（不显示总开关）。 */
  function normalizeModes(info) {
    var list = info && typeof info === 'object' && Array.isArray(info.modes) ? info.modes : [];
    var out = [], seen = {};
    list.forEach(function (m) {
      if (!m || typeof m !== 'object') return;
      var id = str(m.id).trim().toLowerCase();
      if (!/^[a-z][a-z0-9_-]{0,31}$/.test(id) || seen[id]) return;
      seen[id] = true;
      var ex = [];
      (Array.isArray(m.examples) ? m.examples : []).slice(0, 6).forEach(function (e) {
        if (e && typeof e === 'object' && str(e.say).trim()) ex.push({ label: clip(e.label, 12), say: clip(e.say, 120) });
      });
      out.push({ id: id, name: clip(m.name, 24) || id, tagline: clip(m.tagline, 80), prompt_line: clip(m.prompt_line, 40),
                 placeholder: clip(m.placeholder, 80), intro: clip(m.intro, 120), basis: clip(m.basis, 80), examples: ex });
    });
    return out.length >= 2 ? out : [];
  }

  function findModeById(modes, id) {
    for (var i = 0; i < (modes || []).length; i++) if (modes[i].id === id) return modes[i];
    return null;
  }

  /** 该用哪个模式：先看 want（地址里写的），再看 saved（上次记住的），都不行用第一个。没有模式（老后端）时是 ''。 */
  function pickMode(modes, want, saved) {
    if (!modes || !modes.length) return '';
    if (want && findModeById(modes, want)) return want;
    if (saved && findModeById(modes, saved)) return saved;
    return modes[0].id;
  }

  /** 一个对话属于哪个模式。老记录没有 mode，算 CariAi。 */
  function sessionMode(s) {
    var m = s && typeof s === 'object' ? str(s.mode).toLowerCase() : '';
    return m || 'cariai';
  }

  /** 侧栏只列当前模式的对话。mode 为空（老后端）时原样返回。 */
  function sessionsForMode(list, mode) {
    list = Array.isArray(list) ? list : [];
    if (!mode) return list;
    return list.filter(function (s) { return sessionMode(s) === mode; });
  }

  /** 地址 → {mode, path}。#/hspace、#/hspace/task/x、#/cariai/kb；不带模式的（#/new、#/task/x）mode 为 ''。path 为空时是 'new'。 */
  function parseHash(hash) {
    var hs = str(hash).replace(/^#\/?/, '').replace(/\/+$/, '');
    var parts = hs ? hs.split('/') : [];
    var mode = '';
    if (parts.length && MODE_IDS[parts[0].toLowerCase()]) mode = parts.shift().toLowerCase();
    var path = parts.join('/');
    return { mode: mode, path: path || 'new' };
  }

  /** {mode, path} → 地址。CariAi 和老后端不带前缀（以前的地址都还能用）；Hspace 带 #/hspace。 */
  function buildHash(mode, path) {
    path = str(path).replace(/^#?\/*/, '') || 'new';
    if (mode === 'hspace') return '#/hspace' + (path === 'new' ? '' : '/' + path);
    return '#/' + path;
  }

  /** 界面里各处写的 go('#/new')、go('#/kb')：没写模式时补上当前模式。对话的地址按对话自己的模式（knownMode）补。 */
  function withMode(hash, mode, knownMode) {
    var r = parseHash(hash);
    if (r.mode) return buildHash(r.mode, r.path);
    if (/^task\//.test(r.path)) return buildHash(knownMode || '', r.path);
    return buildHash(mode, r.path);
  }

  /** 侧栏导航有哪几项（规格 9.1：两个模式一样，Hspace 里"知识库"排第一，CariAi 里排在后面）。老后端照旧。 */
  function navItems(mode) {
    if (mode === 'hspace') return ['kb', 'memory', 'schedule', 'skills', 'settings'];
    if (mode) return ['memory', 'schedule', 'skills', 'kb', 'settings'];
    return ['kb', 'memory', 'schedule', 'skills', 'settings'];
  }

  /* ---------------- 出处编号 ---------------- */

  var CITE_RE = /\[(\d{1,4}(?:\s*[,，、]\s*\d{1,4})*)\](?!\()/g;

  function citeNums(inner) {
    return str(inner).split(/\s*[,，、]\s*/).map(function (x) { return parseInt(x, 10); }).filter(function (n) { return n > 0; });
  }

  /** 一段文字 → [{text} | {cite: [n…], raw}]。只认 has(n) 为真的编号；括号里有一个不认识就整段当普通文字。 */
  function splitCites(text, has) {
    var s = str(text), out = [], last = 0, m;
    CITE_RE.lastIndex = 0;
    while ((m = CITE_RE.exec(s))) {
      var nums = citeNums(m[1]);
      if (!nums.length || !nums.every(function (n) { return has(n); })) continue;
      if (m.index > last) out.push({ text: s.slice(last, m.index) });
      out.push({ cite: nums, raw: m[0] });
      last = m.index + m[0].length;
    }
    if (last < s.length) out.push({ text: s.slice(last) });
    return out;
  }

  /** 去掉代码块和行内代码（里面的 [1] 不算出处）。 */
  function stripCode(md) {
    return str(md).replace(/(^|\n)(```|~~~)[^\n]*\n[\s\S]*?(\n\2[^\n]*(?=\n|$)|$)/g, '$1').replace(/`[^`\n]+`/g, '');
  }

  /** 一段回答里引用了哪些编号（去重，按出现顺序）。只算 has(n) 为真的；代码里的不算。 */
  function citedNums(text, has) {
    var seen = {}, out = [];
    splitCites(stripCode(stripThink(text)), has).forEach(function (p) {
      (p.cite || []).forEach(function (n) { if (!seen[n]) { seen[n] = true; out.push(n); } });
    });
    return out;
  }

  /** 回答下面那一行小字。Hspace 一处没引用时说明；CariAi 没引用时不写。 */
  function basisText(count, mode) {
    if (count > 0) return '依据 ' + count + ' 处资料';
    return mode === 'hspace' ? '这段回答没有引用资料' : '';
  }

  var VIA_TEXT = { keyword: '关键词', vector: '语义', both: '关键词 + 语义' };

  /** via → 'keyword' | 'vector' | 'both' | ''。接受字符串（keyword / vector / both / hybrid / bm25 / semantic）或数组。 */
  function normVia(v) {
    var list = Array.isArray(v) ? v.map(str) : str(v).toLowerCase().split(/[\s,+|]+/);
    var k = false, vec = false;
    list.forEach(function (x) {
      x = str(x).toLowerCase();
      if (x === 'both' || x === 'hybrid') { k = vec = true; }
      else if (x === 'keyword' || x === 'bm25' || x === 'fts' || x === 'lexical') k = true;
      else if (x === 'vector' || x === 'semantic' || x === 'embedding' || x === 'dense') vec = true;
    });
    return k && vec ? 'both' : k ? 'keyword' : vec ? 'vector' : '';
  }
  function viaLabel(v) { return VIA_TEXT[normVia(v)] || ''; }

  /** 一条命中（规格 3.1 的 hits）→ 界面用的形状。没有编号也收（检索测试的结果没有编号），n 为 0。 */
  function normKbHit(x) {
    if (!x || typeof x !== 'object') return null;
    var n = parseInt(x.n, 10);
    var title = str(x.title) || fileName(str(x.path)) || '资料';
    return { n: n > 0 ? n : 0, doc_id: str(x.doc_id), part_id: str(x.part_id), library: str(x.library), title: title,
             path: str(x.path), loc: str(x.loc), heading: str(x.heading), text: str(x.text), via: normVia(x.via),
             score: typeof x.score === 'number' && isFinite(x.score) ? x.score : null,
             // 规格 9.2 / 9.5：问答对、版本、旧版、标准答案
             kind: str(x.kind), version_label: str(x.version_label), superseded: x.superseded === true,
             newer: str(x.newer), standard: x.standard === true,
             // 第 4.2 节：标准答案用过几次、和问题几乎一样
             uses: typeof x.hits === 'number' && x.hits >= 0 ? Math.round(x.hits) : null, exact: x.exact === true };
  }

  /** 把一次检索的 hits 收进视图：同一个编号后来的盖掉先来的（编号在对话里不变）。返回这次的编号列表。 */
  function collectHits(view, hits) {
    var nums = [];
    if (!view.hits) view.hits = {};
    (Array.isArray(hits) ? hits : []).forEach(function (x) {
      var h = normKbHit(x);
      if (!h || !h.n) return;
      view.hits[h.n] = h;
      if (nums.indexOf(h.n) < 0) nums.push(h.n);
    });
    return nums;
  }

  /** 一个对话里引用过的出处：所有写完的回答里出现过、并且确实有这一条的编号，按编号排。 */
  function citedSources(view) {
    var hits = (view && view.hits) || {}, seen = {};
    function has(n) { return !!hits[n]; }
    ((view && view.items) || []).forEach(function (it) {
      if (it.kind !== 'assistant' || !it.text || it.streaming) return;
      citedNums(it.text, has).forEach(function (n) { seen[n] = true; });
    });
    return Object.keys(seen).map(Number).sort(function (a, b) { return a - b; }).map(function (n) { return hits[n]; });
  }

  /** 一条出处的小标签：[{text, tone}]。标准答案、旧版、问答对、版本。 */
  function hitBadges(hit) {
    if (!hit) return [];
    var out = [];
    if (hit.standard) out.push({ text: '标准答案' + (hit.uses > 0 ? ' · 用过 ' + groupNum(hit.uses) + ' 次' : ''), tone: 'ok' });
    if (hit.superseded) out.push({ text: '旧版', tone: 'warn' });
    if (hit.kind === 'qa' && !hit.standard) out.push({ text: '问答对', tone: '' });
    if (hit.version_label && !hit.superseded) out.push({ text: hit.version_label, tone: '' });
    return out;
  }

  /** 旧版片段下面那句："现行的是《……》"。newer 可能已经带书名号。 */
  function newerText(hit) {
    if (!hit || !hit.superseded) return '';
    var n = str(hit.newer).trim();
    if (!n) return '这是旧版，资料库里有更新的版本';
    return '现行的是' + (/^《/.test(n) ? n : '《' + n + '》');
  }

  /* ---------------- 核对数字（规格 9.3）和反馈（9.5） ---------------- */

  /** grounding 事件的 payload → {cited, unknown, missing: {n: [数字]}, uncited: [数字], ok}。认不出返回 null。 */
  function normGrounding(p) {
    if (!p || typeof p !== 'object') return null;
    function nums(a) { return (Array.isArray(a) ? a : []).map(str).filter(Boolean); }
    var missing = {};
    (Array.isArray(p.checks) ? p.checks : []).forEach(function (c) {
      if (!c || typeof c !== 'object') return;
      var n = parseInt(c.n, 10), m = nums(c.missing);
      if (n > 0 && m.length) missing[n] = (missing[n] || []).concat(m.filter(function (x) { return (missing[n] || []).indexOf(x) < 0; }));
    });
    return { cited: (Array.isArray(p.cited) ? p.cited : []).map(Number).filter(function (n) { return n > 0; }),
             unknown: (Array.isArray(p.unknown_refs) ? p.unknown_refs : []).map(Number).filter(function (n) { return n > 0; }),
             missing: missing, uncited: nums(p.uncited_numbers), ok: p.ok !== false };
  }

  /** 有多少个数字没对上（同一个数字在几个出处里都没找到只算一次）。 */
  function groundingMissCount(g) {
    if (!g) return 0;
    var seen = {};
    Object.keys(g.missing).forEach(function (n) { g.missing[n].forEach(function (x) { seen[x] = true; }); });
    return Object.keys(seen).length;
  }

  /** 回答下面那一行小字的各段：["依据 3 处资料", "有 1 个数字没对上", "有 2 个数字没标出处"]。全对上时只有第一段。 */
  function basisParts(count, mode, g) {
    var out = [], head = basisText(count, mode);
    if (head) out.push({ text: head, tone: count > 0 ? '' : 'muted' });
    var miss = groundingMissCount(g);
    if (miss) out.push({ text: '有 ' + miss + ' 个数字没对上', tone: 'warn' });
    if (g && g.uncited.length) out.push({ text: '有 ' + g.uncited.length + ' 个数字没标出处', tone: 'warn' });
    return out;
  }

  /** 出处标签上的提醒："这个数字在出处里没找到：12.4%"。没有问题时是 ''。 */
  function citeWarn(g, n) {
    var m = g && g.missing[n];
    return m && m.length ? '这个数字在出处里没找到：' + m.join('、') : '';
  }

  /** feedback 事件 → 反馈状态 {rating, note}。rating 为 null 表示取消。 */
  function normFeedback(p) {
    if (!p || typeof p !== 'object') return null;
    var r = p.rating === 'up' || p.rating === 'down' ? p.rating : null;
    return { seq: parseInt(p.seq, 10) || 0, rating: r, note: str(p.note) };
  }

  /** 发消息的请求体里加 depth：只有开了"深入研究"才带 "deep"。 */
  function withDepth(body, deep) {
    var b = Object.assign({}, body);
    if (deep) b.depth = 'deep';
    return b;
  }

  /** 出处的一行：文件名 · 出处。 */
  function hitWhere(hit) {
    if (!hit) return '';
    return [hit.title, hit.loc || hit.heading].filter(Boolean).join(' · ');
  }

  /* ---------------- 资料库 ---------------- */

  /** GET /api/libraries 的一项 → 界面用的形状。 */
  function normLibrary(x) {
    if (!x || typeof x !== 'object' || !x.id) return null;
    var pr = x.progress && typeof x.progress === 'object' ? x.progress : {};
    function n(v) { return typeof v === 'number' && isFinite(v) && v >= 0 ? Math.round(v) : 0; }
    return {
      id: str(x.id), name: str(x.name) || '未命名资料库', note: str(x.note),
      sources: (Array.isArray(x.sources) ? x.sources : []).filter(function (s) { return s && s.path; })
        .map(function (s) { return { id: str(s.id), path: str(s.path), kind: str(s.kind) }; }),
      docs: n(x.docs), parts: n(x.parts), failed: n(x.failed), vectors: n(x.vectors),
      state: x.state === 'indexing' ? 'indexing' : 'ready',
      progress: { total: n(pr.total), done: n(pr.done), failed: n(pr.failed), current: str(pr.current) },
      updated: x.updated || null, synced: x.synced || null, builtin: x.builtin === true,
      // 第 1、5 节：卡片进度、主要语言、标签；公司共享的库（shared）带版本号，可以停用
      cards: normCards(x.cards), lang: str(x.lang), tags: normLibTags(x.tags),
      shared: x.shared === true, version: nonNeg(x.version), enabled: x.enabled !== false,
      v2: 'cards' in x || 'tags' in x
    };
  }

  /** 资料库列表。内置的"标准答案"库（builtin）不算用户的资料库：它在知识库页有自己的一栏，
   *  检索时后端总会带上它，所以不出现在资料库列表、范围选择和"已收录几份"里。 */
  function normalizeLibraries(d) {
    var list = Array.isArray(d) ? d : d && Array.isArray(d.libraries) ? d.libraries : [];
    return list.map(normLibrary).filter(function (l) { return l && !l.builtin; });
  }

  /** kb_progress 事件盖到资料库上（返回新对象，不改原来的）。做完了（done + failed ≥ total）就当已就绪。 */
  function applyKbProgress(lib, p) {
    if (!lib || !p || str(p.library_id) !== lib.id) return lib;
    var pr = { total: +p.total || 0, done: +p.done || 0, failed: +p.failed || 0, current: str(p.current) };
    var finished = pr.total > 0 && pr.done + pr.failed >= pr.total;
    return Object.assign({}, lib, { progress: pr, state: finished ? 'ready' : 'indexing' });
  }

  /** 资料库的状态文字：{text, tone}。tone：ok / busy / warn / empty。 */
  function libraryStateText(lib) {
    if (!lib) return { text: '', tone: '' };
    if (lib.state === 'indexing') {
      var p = lib.progress || {};
      return { text: p.total ? '正在收录 ' + Math.min(p.done + p.failed, p.total) + '/' + p.total : '正在收录…', tone: 'busy' };
    }
    if (lib.failed > 0) return { text: '有 ' + lib.failed + ' 个文件没收进去', tone: 'warn' };
    if (!lib.docs) return { text: lib.sources && lib.sources.length ? '没有能收录的文件' : '还没有文件', tone: 'empty' };
    return { text: '已就绪', tone: 'ok' };
  }

  /** 范围那一行的文字。selected 是选中的资料库编号；空表示全部。 */
  function scopeText(libs, selected) {
    libs = Array.isArray(libs) ? libs : [];
    var ids = (Array.isArray(selected) ? selected : []).filter(function (id) { return libs.some(function (l) { return l.id === id; }); });
    if (!ids.length || ids.length === libs.length) return '全部资料库';
    var names = ids.map(function (id) { return libs.filter(function (l) { return l.id === id; })[0].name; });
    if (names.length <= 2) return names.join('、');
    return names[0] + ' 等 ' + names.length + ' 个资料库';
  }

  /** 勾选 / 取消一个资料库。全部勾上等于"全部"（空数组）。 */
  function toggleScope(libs, selected, id) {
    var all = (Array.isArray(libs) ? libs : []).map(function (l) { return l.id; });
    var cur = (Array.isArray(selected) && selected.length ? selected : all).filter(function (x) { return all.indexOf(x) >= 0; });
    var next = cur.indexOf(id) >= 0 ? cur.filter(function (x) { return x !== id; }) : cur.concat([id]);
    if (!next.length) return cur;          // 至少留一个
    return next.length === all.length ? [] : all.filter(function (x) { return next.indexOf(x) >= 0; });
  }

  /** 新对话页范围下面的那行小字：已收录多少份 + 检索方式。semantic 是 featureGate('semantic_search') 的结果。 */
  function kbStatusText(libs, semantic) {
    libs = Array.isArray(libs) ? libs : [];
    var docs = 0, busy = null;
    libs.forEach(function (l) { docs += l.docs || 0; if (l.state === 'indexing' && !busy) busy = l; });
    var head = '已收录 ' + groupNum(docs) + ' 份资料';
    var busyText = busy ? '「' + busy.name + '」正在收录' + (busy.progress.total ? ' ' + Math.min(busy.progress.done + busy.progress.failed, busy.progress.total) + '/' + busy.progress.total : '') : '';
    var tail = '';
    if (semantic && semantic.ok === false) tail = semantic.fallback || semantic.reason || '语义检索没开，现在用关键词检索';
    return { head: head, busy: busyText, tail: tail, reason: semantic && semantic.ok === false ? semantic.reason : '' };
  }

  var DOC_STATUS = { ok: '已收录', failed: '没收进去', skipped: '跳过了' };
  var DOC_KIND = { doc: '文档', slides: 'PPT', sheet: '表格', text: '文本', qa: '问答对' };
  function docStatusText(s) { return DOC_STATUS[s] || (s ? str(s) : '已收录'); }
  function docKindText(k) { return DOC_KIND[k] || (k ? str(k) : ''); }

  /** 文档表的筛选：按名字（标题或路径里含这几个字）和状态（'' 表示全部）。 */
  function filterDocs(docs, q, status, tag) {
    var k = str(q).trim().toLowerCase();
    return (Array.isArray(docs) ? docs : []).filter(function (d) {
      if (!d) return false;
      if (status && (d.status || 'ok') !== status) return false;
      if (tag && strList(d.tags).indexOf(tag) < 0) return false;
      if (!k) return true;
      return (str(d.title) + ' ' + str(d.path) + ' ' + str(d.summary)).toLowerCase().indexOf(k) >= 0;
    });
  }

  /** 资料库的名字：按名字（不分大小写）或编号找。/范围 的参数用。 */
  function matchLibraries(libs, arg) {
    var a = str(arg).trim();
    if (!a) return null;
    if (/^(全部|所有|all)$/i.test(a)) return [];
    var whole = (libs || []).filter(function (l) { return l.name.toLowerCase() === a.toLowerCase(); })[0];
    if (whole) return [whole.id];
    var want = a.split(/[\s,，、]+/).filter(Boolean), out = [];
    for (var i = 0; i < want.length; i++) {
      var w = want[i].toLowerCase();
      var hit = (libs || []).filter(function (l) { return l.id === want[i] || l.name.toLowerCase() === w; })[0] ||
        ((libs || []).filter(function (l) { return l.name.toLowerCase().indexOf(w) >= 0; }).length === 1
          ? (libs || []).filter(function (l) { return l.name.toLowerCase().indexOf(w) >= 0; })[0] : null);
      if (!hit) return null;
      if (out.indexOf(hit.id) < 0) out.push(hit.id);
    }
    return out;
  }

  /** /api/capabilities 里的 embedding 段 → {engine, model, alive, dims, kb_engine} 或 null。 */
  function normEmbedding(e) {
    if (!e || typeof e !== 'object') return null;
    return { engine: str(e.engine), model: str(e.model), alive: e.alive === true ? true : e.alive === false ? false : null,
             dims: posNum(e.dims), kb_engine: str(e.kb_engine) };
  }

  var KB_ENGINE_TEXT = { langchain: 'LangChain（向量库 Chroma）', builtin: '内置（SQLite 加 numpy）' };
  function kbEngineText(k) { return KB_ENGINE_TEXT[k] || (k ? str(k) : '未知'); }

  /** 设置页"模型能力"下面那一行向量模型的文字。 */
  function embeddingLine(e) {
    if (!e) return '';
    if (!e.model || e.engine === 'off') return '没有接向量模型';
    return [e.model, e.alive === true ? '在线' : e.alive === false ? '连不上' : '', e.dims ? e.dims + ' 维' : ''].filter(Boolean).join(' · ');
  }

  /* ================================================================
   * 借鉴开源项目这一轮（docs/借鉴开源项目.md 第 7 节）的纯逻辑：
   * 文档卡片、检索范围（标签、指定文件、#）、带参数的模板、没答上来的问题、检索评测、工具组、公司共享目录
   * ================================================================ */

  function nonNeg(v) { return typeof v === 'number' && isFinite(v) && v >= 0 ? Math.round(v) : 0; }
  function strList(a) { return (Array.isArray(a) ? a : []).map(function (x) { return str(x).trim(); }).filter(Boolean); }

  /* ---------- 文档卡片（第 1 节） ---------- */

  var LANG_TEXT = { zh: '中文为主', en: '英文为主', mixed: '中英混合' };
  function langText(l) { return LANG_TEXT[str(l)] || ''; }

  /** 资料库的 cards：{total, ready, pending, failed}；没有这个字段返回 null（老后端）。 */
  function normCards(c) {
    if (!c || typeof c !== 'object') return null;
    // 真后端多给：extract（开头摘录的份数）、mode（model / extract / off）、reason（不是 model 时的原话）、writing（后台正在写）
    return { total: nonNeg(c.total), ready: nonNeg(c.ready), pending: nonNeg(c.pending), failed: nonNeg(c.failed),
             extract: nonNeg(c.extract), mode: str(c.mode), reason: str(c.reason), writing: c.writing === true ? true : c.writing === false ? false : null };
  }

  /** "摘要 180 / 212，后台在写"。全写完时"摘要都写好了"；没有卡片信息时 ''。 */
  function cardStatsText(c) {
    c = normCards(c);
    if (!c || !c.total) return '';
    // 模型写不了（演示模式、没接模型）或设置里关了：不说"后台在写"，只说现在有什么，原因另外一行（cardsReason）
    if (c.mode === 'off') return '文档摘要关着，只有目录和开头摘录';
    if (c.mode === 'extract') {
      var ex = c.extract || Math.max(0, c.total - c.ready);
      if (c.ready === 0 || ex >= c.total) return '摘要先用开头摘录';
      return '摘要 ' + groupNum(c.ready) + ' / ' + groupNum(c.total) + '，其余 ' + groupNum(ex) + ' 份先用开头摘录';
    }
    var head = '摘要 ' + groupNum(c.ready) + ' / ' + groupNum(c.total);
    var tail = [];
    if (c.pending > 0) tail.push(c.writing === false ? groupNum(c.pending) + ' 份等着写' : '后台在写');
    if (c.failed > 0) tail.push(groupNum(c.failed) + ' 份没写成');
    if (!tail.length && c.ready >= c.total) return '摘要都写好了';
    return head + (tail.length ? '，' + tail.join('，') : '');
  }

  /** 摘要不是模型在写时的原因（后端原话）；模型在写时是 ''。 */
  function cardsReason(c) {
    c = normCards(c);
    return c && c.mode && c.mode !== 'model' ? c.reason : '';
  }

  /** "后台在写"那个跳动的小点：只在模型真的在写时。 */
  function cardsBusy(c) {
    c = normCards(c);
    return !!c && c.pending > 0 && (c.mode === 'model' || !c.mode) && c.writing !== false;
  }

  /** kb_cards 事件盖到资料库上（返回新对象）。 */
  function applyKbCards(lib, p) {
    if (!lib || !p || str(p.library_id) !== lib.id) return lib;
    var old = lib.cards || { total: 0, ready: 0, pending: 0, failed: 0 };
    var c = { total: p.total != null ? nonNeg(p.total) : old.total, ready: p.ready != null ? nonNeg(p.ready) : old.ready,
              pending: p.pending != null ? nonNeg(p.pending) : old.pending, failed: p.failed != null ? nonNeg(p.failed) : old.failed };
    return Object.assign({}, lib, { cards: c });
  }

  var SUMMARY_BY_TEXT = { extract: '开头摘录', user: '你改过的', model: '' };
  function summaryByText(by) { return SUMMARY_BY_TEXT[str(by)] || ''; }

  /** 文档表里的一份文档：原来的字段原样保留，补上卡片的几项。hasCard 为假表示后端还没有文档卡片。 */
  function normDoc(x) {
    if (!x || typeof x !== 'object') return null;
    var d = Object.assign({}, x);
    d.id = str(x.id);
    d.summary = str(x.summary);
    d.summary_by = str(x.summary_by);
    d.card_state = str(x.card_state);
    d.tags = strList(x.tags);
    d.lang = str(x.lang);
    d.version_label = str(x.version_label);
    d.outline_count = nonNeg(x.outline_count);
    d.hasCard = 'summary' in x || 'card_state' in x || 'summary_by' in x;
    return d;
  }

  /** 摘要的第一行（文档表里灰字显示）。 */
  function summaryLine(d, n) {
    var s = str(d && d.summary).replace(/\r/g, '').split('\n').map(function (x) { return x.trim(); }).filter(Boolean)[0] || '';
    return clip(s, n || 80);
  }

  /** GET /api/kb/docs/<id>/card → 界面用的形状。认不出时返回 null。 */
  function normCard(d) {
    if (!d || typeof d !== 'object') return null;
    var doc = d.doc && typeof d.doc === 'object' ? d.doc : {};
    var outline = (Array.isArray(d.outline) ? d.outline : []).filter(function (o) { return o && (o.title || o.loc); }).map(function (o) {
      var lv = parseInt(o.level, 10);
      return { level: lv >= 1 && lv <= 6 ? lv : 1, title: str(o.title) || str(o.loc), loc: str(o.loc), section_id: str(o.section_id) };
    });
    return {
      doc: { id: str(doc.id), title: str(doc.title) || fileName(str(doc.path)) || '文档', path: str(doc.path), kind: str(doc.kind),
             library_id: str(doc.library_id), library: str(doc.library), version_label: str(doc.version_label), updated: doc.updated || null },
      summary: str(d.summary), summary_by: str(d.summary_by), keywords: strList(d.keywords), outline: outline,
      tags: strList(d.tags), lang: str(d.lang), card_state: str(d.card_state), card_at: d.card_at || null
    };
  }

  /** 卡片上摘要那块的状态说明。 */
  function cardStateText(c) {
    if (!c) return '';
    if (c.card_state === 'failed') return '摘要没写成。可以点"重新写摘要"再试一次。';
    if (c.card_state === 'outline' || (!c.summary && c.card_state !== 'ready')) return c.summary ? '后台还在写摘要，先显示开头摘录。' : '后台还在写摘要。';
    return '';
  }

  var TAG_MAX = 10, TAG_LEN = 20;

  /** 加一个标签：去掉首尾空白，1 到 20 个字，最多 10 个，重复的不加。返回 {tags, error}。 */
  function addTag(tags, raw) {
    var list = strList(tags);
    var t = str(raw).replace(/\s+/g, ' ').trim().replace(/^#+|^＃+/, '');
    if (!t) return { tags: list, error: '' };
    if (t.length > TAG_LEN) return { tags: list, error: '标签最多 ' + TAG_LEN + ' 个字。' };
    if (list.some(function (x) { return x.toLowerCase() === t.toLowerCase(); })) return { tags: list, error: '已经有这个标签了。' };
    if (list.length >= TAG_MAX) return { tags: list, error: '一份文件最多 ' + TAG_MAX + ' 个标签。' };
    return { tags: list.concat([t]), error: '' };
  }

  function removeTag(tags, t) { return strList(tags).filter(function (x) { return x !== t; }); }

  /** 资料库的标签：[{tag, docs}]，按文档数排，最多 30 个。 */
  function normLibTags(a) {
    return (Array.isArray(a) ? a : []).map(function (x) {
      if (typeof x === 'string') return { tag: x.trim(), docs: 0 };
      return x && typeof x === 'object' ? { tag: str(x.tag).trim(), docs: nonNeg(x.docs) } : null;
    }).filter(function (x) { return x && x.tag; }).sort(function (a, b) { return b.docs - a.docs; }).slice(0, 30);
  }

  /** 几个资料库的标签合在一起（同名的文档数相加）。范围菜单用。 */
  function mergeTags(libs) {
    var idx = {}, out = [];
    (Array.isArray(libs) ? libs : []).forEach(function (l) {
      (l && l.tags || []).forEach(function (t) {
        if (!(t.tag in idx)) { idx[t.tag] = out.length; out.push({ tag: t.tag, docs: 0 }); }
        out[idx[t.tag]].docs += t.docs;
      });
    });
    return out.sort(function (a, b) { return b.docs - a.docs; });
  }

  /* ---------- 检索范围：资料库、标签、指定文件（第 2.4 节） ---------- */

  /** {libraries, docs, tags} 都是字符串列表。 */
  function normScope(s) {
    s = s && typeof s === 'object' ? s : {};
    return { libraries: strList(s.libraries), docs: strList(s.docs), tags: strList(s.tags) };
  }

  function scopeEmpty(s) { s = normScope(s); return !s.libraries.length && !s.docs.length && !s.tags.length; }

  /** 发请求时带的范围：只带有值的几项。 */
  function scopeBody(s) {
    s = normScope(s);
    var b = {};
    if (s.libraries.length) b.libraries = s.libraries;
    if (s.docs.length) b.docs = s.docs;
    if (s.tags.length) b.tags = s.tags;
    return b;
  }

  /** 列表里加或去掉一项（返回新列表）。 */
  function toggleIn(list, x) {
    list = strList(list);
    return list.indexOf(x) >= 0 ? list.filter(function (y) { return y !== x; }) : list.concat([x]);
  }

  /** 输入框上方的小标签：[{kind: lib|tag|doc, id, label}]。资料库只在没选全部时列出。names：文档编号 → 文件名。 */
  function scopeChips(libs, s, names) {
    libs = Array.isArray(libs) ? libs : [];
    s = normScope(s);
    names = names || {};
    var out = [];
    var ids = s.libraries.filter(function (id) { return libs.some(function (l) { return l.id === id; }); });
    if (ids.length && ids.length < libs.length) {
      ids.forEach(function (id) { out.push({ kind: 'lib', id: id, label: libs.filter(function (l) { return l.id === id; })[0].name }); });
    }
    s.tags.forEach(function (t) { out.push({ kind: 'tag', id: t, label: '标签：' + t }); });
    s.docs.forEach(function (id) { out.push({ kind: 'doc', id: id, label: names[id] || '一份文件' }); });
    return out;
  }

  /** 范围按钮上的字："全部资料库"、"公司 SOP"、"标签：报销"、"差旅管理办法.docx"、"3 份文件"，几样用" · "连起来。 */
  function scopeLabel(libs, s, names) {
    s = normScope(s);
    names = names || {};
    var parts = [];
    var lt = scopeText(libs, s.libraries);
    if (lt !== '全部资料库' || (!s.tags.length && !s.docs.length)) parts.push(lt);
    if (s.tags.length) parts.push('标签：' + (s.tags.length <= 2 ? s.tags.join('、') : s.tags[0] + ' 等 ' + s.tags.length + ' 个'));
    if (s.docs.length === 1) parts.push(names[s.docs[0]] ? clip(fileName(names[s.docs[0]]), 24) : '1 份文件');
    else if (s.docs.length > 1) parts.push(s.docs.length + ' 份文件');
    return parts.join(' · ');
  }

  var HASH_CHARS = '#＃';

  /** 光标前面是不是正在写 "#文件名"：# 在开头或者前面是空白，# 到光标之间没有空白。
   *  返回 {start: # 的位置, end: 光标, q: # 后面已经写的字} 或 null。 */
  function hashQuery(value, caret) {
    var v = str(value);
    var end = typeof caret === 'number' && caret >= 0 && caret <= v.length ? caret : v.length;
    for (var i = end - 1; i >= 0; i--) {
      var ch = v.charAt(i);
      if (/\s/.test(ch)) return null;
      if (HASH_CHARS.indexOf(ch) >= 0) {
        if (i > 0 && !/\s/.test(v.charAt(i - 1))) return null;
        var q = v.slice(i + 1, end);
        if (q.length > 40) return null;
        return { start: i, end: end, q: q };
      }
    }
    return null;
  }

  /** @ 用本地工作区，# 继续限定知识库。只识别独立的 @，避免干扰邮箱地址。 */
  function workspaceQuery(value, caret) {
    var v = str(value).slice(0, caret), m = /(?:^|[^a-z0-9_.+\-@＠])[@＠]([^\n\r@＠]*)$/i.exec(v);
    if (!m || /^\s/.test(m[1])) return null;
    var q = m[1].replace(/\\/g, '/');
    var tok = { start: v.length - m[1].length - 1, end: v.length, q: q, workspace: true };
    if (q.length > 512 || /^(?:\/|[a-z]:)/i.test(q) || q.split('/').some(function (s, i, parts) {
      return s === '..' || i < parts.length - 1 && (s.startsWith('.') || s.startsWith('~$'));
    })) tok.blocked = true;
    return tok;
  }

  /** 从草稿中去掉已经转换成引用的 @ 或 # 字段。返回 {value, caret}。 */
  function dropHashToken(value, tok) {
    var v = str(value);
    if (!tok) return { value: v, caret: v.length };
    var before = v.slice(0, tok.start), after = v.slice(tok.end);
    if (/\s$/.test(before) && /^\s/.test(after)) after = after.replace(/^\s+/, '');
    return { value: before + after, caret: before.length };
  }

  /** 按文件名、摘要、标签找文档。文件名命中的排前面。最多 limit 份（默认 30）。 */
  function searchDocs(docs, q, limit) {
    var k = str(q).trim().toLowerCase().replace(/\s+/g, '');
    var list = (Array.isArray(docs) ? docs : []).filter(function (d) { return d && d.id && (d.status || 'ok') === 'ok'; });
    var scored = list.map(function (d, i) {
      if (!k) return { d: d, i: i, s: 1 };
      var t = str(d.title || fileName(d.path)).toLowerCase();
      var s = matchScore(k, t);
      if (s >= 10 && t.indexOf(k) < 0) s = 8;          // 只是零散对上的字，排在摘要命中之后
      if (s < 50) {
        var rest = (str(d.summary) + ' ' + strList(d.tags).join(' ') + ' ' + str(d.path)).toLowerCase();
        if (rest.indexOf(k) >= 0) s = Math.max(s, 30);
      }
      return { d: d, i: i, s: s };
    }).filter(function (x) { return x.s > 0; });
    scored.sort(function (a, b) { return b.s - a.s || a.i - b.i; });
    return scored.slice(0, limit || 30).map(function (x) { return x.d; });
  }

  /* ---------- 带参数的模板（第 6 节） ---------- */

  var TPL_TYPES = ['text', 'month', 'date', 'number', 'file', 'library', 'choice'];
  var TPL_RE = /\{\{\s*([^{}]*?)\s*\}\}/g;

  /** {{…}} 里的一段 → {name, type, options, required}；写法不对返回 null。
   *  月份 / 月份:month / 部门:choice=销售|市场 / 备注? / 备注?:text */
  function parseTplSlot(raw) {
    var s = str(raw).trim();
    if (!s) return null;
    var name = s, spec = '';
    var c = s.search(/[:：]/);
    if (c >= 0) { name = s.slice(0, c).trim(); spec = s.slice(c + 1).trim(); }
    var optional = false;
    if (/[?？]$/.test(name)) { optional = true; name = name.slice(0, -1).trim(); }
    if (/[?？]$/.test(spec)) { optional = true; spec = spec.slice(0, -1).trim(); }
    if (!name || name.length > 30 || /[{}]/.test(name)) return null;
    var type = 'text', options = [];
    if (spec) {
      var eq = spec.indexOf('=');
      var t = (eq >= 0 ? spec.slice(0, eq) : spec).trim().toLowerCase();
      if (TPL_TYPES.indexOf(t) < 0) return null;
      type = t;
      if (eq >= 0) options = spec.slice(eq + 1).split(/[|｜]/).map(function (x) { return x.trim(); }).filter(Boolean);
      if (type === 'choice' && !options.length) return null;
    }
    return { name: name, label: name, type: type, options: options, required: !optional, 'default': '' };
  }

  /** 从 prompt 里解析出空（按出现顺序，同名的只算一次）。 */
  function parseTplParams(prompt) {
    var out = [], seen = {}, m;
    var s = str(prompt);
    TPL_RE.lastIndex = 0;
    while ((m = TPL_RE.exec(s))) {
      var p = parseTplSlot(m[1]);
      if (!p || seen[p.name]) continue;
      seen[p.name] = true;
      out.push(p);
    }
    return out;
  }

  /** 后端给的 params（形如 [{name, label?, type?, options?, default?, required?}]）整理一下。 */
  function normTplParams(list) {
    var out = [], seen = {};
    (Array.isArray(list) ? list : []).forEach(function (p) {
      if (!p || typeof p !== 'object') return;
      var name = str(p.name).trim();
      if (!name || seen[name]) return;
      seen[name] = true;
      var type = TPL_TYPES.indexOf(str(p.type)) >= 0 ? str(p.type) : 'text';
      var options = strList(p.options);
      if (type === 'choice' && !options.length) type = 'text';
      out.push({ name: name, label: str(p.label).trim() || name, type: type, options: options,
                 required: p.required !== false, 'default': p['default'] == null ? '' : str(p['default']) });
    });
    return out;
  }

  /** 一条模板的空：有 params 以它为准，没有就从 prompt 里解析。 */
  function tplParams(t) {
    if (!t) return [];
    if (Array.isArray(t.params) && t.params.length) return normTplParams(t.params);
    return parseTplParams(t.prompt);
  }

  /** 填好的值放进 prompt。可选的空没填：连同它前面紧挨着的标点一起去掉。填进去的值是普通文字，不再解析里面的 {{}}。 */
  function renderTpl(prompt, values, preview, params) {
    values = values || {};
    var defs = Object.create(null), s = str(prompt), out = '', pos = 0;
    (params || []).forEach(function (p) { defs[p.name] = p; });
    // 和后端一致，只遍历原始模板。填进来的值可能包含连续空格或花括号。
    s.replace(/\{\{\s*([^{}]*?)\s*\}\}/g, function (all, inner, start) {
      var slot = parseTplSlot(inner);
      if (!slot || (params && !defs[slot.name])) return all;
      var p = defs[slot.name] || slot;
      var v = Object.prototype.hasOwnProperty.call(values, p.name) ? str(values[p.name]).trim() : '';
      out += s.slice(pos, start);
      if (v || p['default']) out += v || p['default'];
      else if (!p.required) out = out.trimEnd().replace(/[，,、；;：:。.！!？?]$/, '').trimEnd();
      else out += preview ? '「' + p.name + '」' : all;
      pos = start + all.length;
      return all;
    });
    return out + s.slice(pos);
  }

  /** 必填没填的空（名字列表）。 */
  function tplMissing(params, values) {
    values = values || {};
    return (Array.isArray(params) ? params : []).filter(function (p) {
      return p.required && !str(values[p.name]).trim();
    }).map(function (p) { return p.name; });
  }

  /** 写法不对的 {{…}}（"我的模板"编辑时提示）：返回原样的几段。 */
  function tplSlotProblems(prompt) {
    var out = [], m, s = str(prompt);
    TPL_RE.lastIndex = 0;
    while ((m = TPL_RE.exec(s))) if (!parseTplSlot(m[1]) && out.indexOf(m[0]) < 0) out.push(m[0]);
    return out;
  }

  /** "解析出了几个空"那一行：["月份（年月）", "部门（选一个：销售 / 市场）", "备注（可不填）"]。 */
  function tplParamsText(params) {
    return (Array.isArray(params) ? params : []).map(function (p) {
      var t = p.type === 'choice' ? '选一个：' + p.options.join(' / ') : tplTypeText(p.type);
      return p.label + '（' + t + (p.required ? '' : '，可不填') + '）';
    });
  }

  var TPL_TYPE_TEXT = { text: '文字', month: '年月', date: '日期', number: '数字', file: '文件夹里的文件', library: '资料库', choice: '选一个' };
  function tplTypeText(t) { return TPL_TYPE_TEXT[t] || '文字'; }

  var TPL_SOURCE_TEXT = { builtin: '', user: '我的', shared: '公司' };
  function tplSourceText(s) { return TPL_SOURCE_TEXT[str(s)] || ''; }

  /* ---------- 没答上来的问题、标准答案、检索评测（第 4 节） ---------- */

  var GAP_REASON = { no_hit: '资料里没找到', down: '回答被标了不对' };
  function gapReasonText(r) { return GAP_REASON[str(r)] || (r ? str(r) : ''); }

  function normGap(x) {
    if (!x || typeof x !== 'object' || x.id == null || !str(x.question).trim()) return null;
    return { id: str(x.id), question: str(x.question).trim(), reason: str(x.reason), count: Math.max(1, nonNeg(x.count)),
             first_ts: x.first_ts || null, last_ts: x.last_ts || null, session_id: str(x.session_id), seq: parseInt(x.seq, 10) || 0,
             status: str(x.status) || 'open', note: str(x.note), answer_id: str(x.answer_id) };
  }

  /** 按次数、再按最近一次排。 */
  function normGaps(d) {
    var list = Array.isArray(d) ? d : d && Array.isArray(d.gaps) ? d.gaps : d && Array.isArray(d.items) ? d.items : [];
    return list.map(normGap).filter(Boolean).sort(function (a, b) { return b.count - a.count || (b.last_ts || 0) - (a.last_ts || 0); });
  }

  /** 标准答案下面那句"用过 N 次"。后端没有 hits 字段时是 ''。 */
  function answerUseText(a) {
    if (!a || typeof a.hits !== 'number') return '';
    return a.hits > 0 ? '用过 ' + groupNum(a.hits) + ' 次' : '还没用过';
  }

  /** 应命中的文件：分号、顿号、换行分开。 */
  function parseExpect(text) {
    var seen = {};
    return str(text).split(/[;；、\n]+/).map(function (x) { return x.trim(); }).filter(function (x) {
      if (!x || seen[x]) return false; seen[x] = true; return true;
    });
  }

  function normEvalRun(r) {
    if (!r || typeof r !== 'object') return null;
    return { id: str(r.id), ts: r.ts || null, mode: str(r.mode) || 'auto', total: nonNeg(r.total), hit1: nonNeg(r.hit1), hit3: nonNeg(r.hit3),
             hit5: nonNeg(r.hit5), ms: typeof r.ms === 'number' ? r.ms : null,
             hasMisses: Array.isArray(r.misses),      // 列表里的历次结果不带明细，只有刚跑完的这次带
             misses: (Array.isArray(r.misses) ? r.misses : []).filter(Boolean).map(function (m) {
               return { question: str(m.question), expect: strList(m.expect), got: strList(m.got) };
             }) };
  }

  /** GET /api/kb/eval → {items, runs}，runs 新的在前。 */
  function normEval(d) {
    d = d && typeof d === 'object' ? d : {};
    var items = (Array.isArray(d.items) ? d.items : []).filter(function (x) { return x && x.id != null && str(x.question).trim(); })
      .map(function (x) { return { id: str(x.id), question: str(x.question).trim(), expect: strList(x.expect), note: str(x.note) }; });
    var runs = (Array.isArray(d.runs) ? d.runs : []).map(normEvalRun).filter(Boolean)
      .sort(function (a, b) { return (b.ts || 0) - (a.ts || 0); });
    return { items: items, runs: runs };
  }

  /** 命中率（整数百分比）。 */
  function evalPct(run, k) {
    if (!run || !run.total) return 0;
    return Math.round((run['hit' + k] || 0) / run.total * 100);
  }

  /** 和上一次比：[{k, pct, delta}]，delta 是百分点，没有上一次时为 null。 */
  function evalCompare(cur, prev) {
    return [1, 3, 5].map(function (k) {
      var pct = evalPct(cur, k);
      return { k: k, pct: pct, delta: prev && prev.total ? pct - evalPct(prev, k) : null };
    });
  }

  function deltaText(d) {
    if (d == null) return '';
    if (d > 0) return '比上次高 ' + d + ' 点';
    if (d < 0) return '比上次低 ' + (-d) + ' 点';
    return '和上次一样';
  }

  var EVAL_MODE_TEXT = { auto: '自动', keyword: '只用了关键词', hybrid: '关键词 + 语义' };
  function evalModeText(m) { return EVAL_MODE_TEXT[str(m)] || str(m); }

  /* ---------- 工具组（第 3 节） ---------- */

  var TOOLSET_NAMES = { core: '常用工具', files: '整理文件', excel: '处理 Excel', analysis: '查询和比对表格', docs: '生成 Word 和 PPT', kb: '查公司资料库',
    kb_add: '收录资料', memory: '记忆和历史', browser: '操作网页', desktop: '操作桌面程序', web: '联网搜索', code: '代码和图表',
    office_review: '文档复核', folders: '新建文件夹', auto: '定时任务和技能' };

  /** 组的中文名。list 是 GET /api/toolsets 的结果（有就用它的 name）；mcp:名字 → "外部系统：名字"。 */
  function toolsetName(id, list) {
    id = str(id);
    var hit = (Array.isArray(list) ? list : []).filter(function (g) { return g && str(g.id) === id; })[0];
    if (hit && str(hit.name)) return str(hit.name);
    if (/^mcp:/.test(id)) return '外部系统：' + id.slice(4);
    return TOOLSET_NAMES[id] || id;
  }

  /** /status 的 toolset → 整理后的形状；没有返回 null。 */
  function normToolset(t) {
    if (!t || typeof t !== 'object') return null;
    return { lazy: t.lazy === true, loaded: strList(t.loaded), unloaded: strList(t.unloaded),
             chars: typeof t.chars === 'number' ? t.chars : null, chars_all: typeof t.chars_all === 'number' ? t.chars_all : null,
             // 真后端多给 groups：[{id, name, desc, tools, loaded, why, chars}]，组名以它为准
             groups: (Array.isArray(t.groups) ? t.groups : []).filter(function (g) { return g && g.id; }) };
  }

  function approxChars(n) {
    if (typeof n !== 'number' || !isFinite(n) || n <= 0) return '';
    return '约 ' + groupNum(n < 1000 ? n : Math.round(n / 100) * 100) + ' 字符';
  }

  /** "带了 5 组（约 6,100 字符），没带 4 组"；按需加载关着时 "全部带上（约 12,900 字符）"。 */
  function toolsetLine(t) {
    t = normToolset(t);
    if (!t) return '';
    var c = approxChars(t.chars);
    if (!t.lazy) return '全部带上' + (c || approxChars(t.chars_all) ? '（' + (c || approxChars(t.chars_all)) + '）' : '');
    return '带了 ' + t.loaded.length + ' 组' + (c ? '（' + c + '）' : '') + (t.unloaded.length ? '，没带 ' + t.unloaded.length + ' 组' : '');
  }

  /* ---------- 公司共享目录、被锁住的设置（第 5 节） ---------- */

  /** key 是不是被锁住了：列表里有它本身或它的上一级（"kb" 锁住 "kb.top_k"）。 */
  function isLocked(locked, key) {
    key = str(key);
    return strList(locked).some(function (k) { return k === key || key.indexOf(k + '.') === 0; });
  }

  /** 这一节里被锁住的键（它本身、上一级、或者下面的某一项）。 */
  function lockedUnder(locked, prefix) {
    prefix = str(prefix);
    return strList(locked).filter(function (k) { return k === prefix || k.indexOf(prefix + '.') === 0 || prefix.indexOf(k + '.') === 0; });
  }

  var SETTING_KEY_TEXT = { endpoints: '模型服务', embedding: '向量模型', rerank: '重排模型', asr: '语音识别', web: '联网',
    'desktop.enabled': 'Windows 桌面操作',
    browser: '操作网页', 'browser.allowed_domains': '允许打开的网站', 'browser.blocked_domains': '不许打开的网站', kb: '资料库检索',
    'kb.top_k': '每次检索取几条', 'kb.min_cover': '关键词检索的门槛', 'kb.min_sim': '语义检索的门槛', 'kb.cards': '文档摘要',
    tools: '工具', 'tools.lazy': '工具按需加载', 'tools.loop_guard': '重复调用检测', 'ui.theme': '主题', approval_mode: '批准方式',
    mcp_servers: '连接器', default_folder: '默认文件夹', shared: '共享目录', 'model.caps': '模型能力' };
  /** 设置项的中文名；不认识的原样返回。 */
  function settingKeyText(k) { k = str(k); return SETTING_KEY_TEXT[k] || (SETTING_KEY_TEXT[k.split('.')[0]] ? SETTING_KEY_TEXT[k.split('.')[0]] + '（' + k + '）' : k); }

  var SHARED_LIB_STATE = { ok: '已是最新', updating: '正在更新', outdated: '有新版本', error: '同步出错' };
  var VECTORS_TEXT = { ok: '语义检索可用', mismatch: '向量模型和本机不一样，只用关键词', none: '只有关键词' };

  function normSharedLib(x) {
    if (!x || typeof x !== 'object' || !x.id) return null;
    var state = SHARED_LIB_STATE[str(x.state)] ? str(x.state) : 'ok';
    return { id: str(x.id), name: str(x.name) || '资料库', version: nonNeg(x.version), local_version: nonNeg(x.local_version), state: state,
             docs: nonNeg(x.docs), parts: nonNeg(x.parts), vectors: str(x.vectors), built: x.built || null,
             vectors_why: str(x.vectors_why), error: str(x.error), enabled: x.enabled !== false };
  }

  /** GET /api/shared → 整理后的形状。 */
  function normShared(d) {
    d = d && typeof d === 'object' ? d : {};
    var st = d.settings && typeof d.settings === 'object' ? d.settings : {};
    return {
      dir: str(d.dir), configured: d.configured === true || (d.configured !== false && !!str(d.dir)), ok: d.ok === true, error: str(d.error),
      name: str(d.name), contact: str(d.contact), writable: d.writable === true, checked: d.checked || null, synced: d.synced || null,
      skills: nonNeg(d.skills), templates: nonNeg(d.templates),
      locked: strList(st.locked), defaults: strList(st.defaults),
      ignored: (Array.isArray(st.ignored) ? st.ignored : []).filter(function (x) { return x && x.key; }).map(function (x) { return { key: str(x.key), why: str(x.why) }; }),
      libraries: (Array.isArray(d.libraries) ? d.libraries : []).map(normSharedLib).filter(Boolean),
      notes: strList(d.notes), checking: d.checking === true,
      sync_minutes: typeof d.sync_minutes === 'number' ? d.sync_minutes : null
    };
  }

  /** 共享目录的一句话状态：{text, tone}。 */
  function sharedStateText(s, nowMs) {
    if (!s || !s.configured) return { text: '没有设置。各台电脑各用各的。', tone: 'empty' };
    if (s.checking) return { text: '正在检查…', tone: 'busy' };
    if (s.ok) return { text: '连上了' + (s.name ? '：' + s.name : ''), tone: 'ok' };
    var when = s.synced ? '，现在用的是上次同步的内容（' + formatTime(s.synced, nowMs) + '）' : '';
    return { text: '连不上' + when + (s.error ? '。' + s.error : ''), tone: 'warn' };
  }

  /** 一个共享资料库的版本那一行："第 7 版"、"本机第 6 版，有第 7 版"。 */
  function sharedLibText(l) {
    if (!l) return '';
    if (l.state === 'updating') return '正在更新到第 ' + l.version + ' 版';
    if (l.state === 'outdated' && l.local_version && l.local_version !== l.version) return '本机第 ' + l.local_version + ' 版，有第 ' + l.version + ' 版';
    if (l.state === 'error') return '第 ' + (l.local_version || l.version) + ' 版 · 同步出错';
    return '第 ' + (l.version || l.local_version) + ' 版';
  }

  /* ---------------- 钩子（docs/钩子.md）：数据整理和文字 ---------------- */

  var HOOK_OUTCOME = { ok: '通过', context: '补充了一段话', ask: '要求先问你', deny: '拦下了', error: '钩子自己出错了' };
  var HOOK_EVENTS = [
    { id: 'user_message', name: '发消息之前', kind: 'gate', can: '拦下这条消息，或者给模型补充一段话', match: '', match_hint: '不用填' },
    { id: 'pre_tool', name: '工具执行之前', kind: 'gate', can: '拦下这一步，或者要求先问你', match: 'tool', match_hint: '工具名，例如 run_python 或 write_*|edit_file；空着是全部' },
    { id: 'post_tool', name: '工具执行之后', kind: 'context', can: '给模型补充一段话（例如检查结果）', match: 'tool', match_hint: '工具名，例如 write_xlsx；空着是全部' },
    { id: 'task_end', name: '一轮做完', kind: 'notify', can: '通知、归档（不能拦）', match: 'status', match_hint: 'done、failed、cancelled；空着是全部' },
    { id: 'needs_you', name: '等你处理', kind: 'notify', can: '通知（不能拦）', match: 'kind', match_hint: 'approval（等批准）、question（等回答）、paused（停下了）；空着是全部' },
    { id: 'artifact', name: '产出了文件', kind: 'notify', can: '通知、复制到别处（不能拦）', match: 'path', match_hint: '文件路径，例如 *.xlsx；空着是全部' }
  ];

  /** GET /api/hooks 的结果整理成界面用的。缺的补上默认值，不成样子的丢掉。 */
  function normalizeHooks(d) {
    d = d && typeof d === 'object' ? d : {};
    var events = (Array.isArray(d.events) ? d.events : []).filter(function (e) { return e && e.id; }).map(function (e) {
      return { id: str(e.id), name: str(e.name) || str(e.id), kind: str(e.kind), can: str(e.can), match: str(e.match), match_hint: str(e.match_hint) };
    });
    if (!events.length) events = HOOK_EVENTS.slice();
    var known = {};
    events.forEach(function (e) { known[e.id] = e; });
    var rules = (Array.isArray(d.rules) ? d.rules : []).filter(function (r) { return r && typeof r === 'object' && known[str(r.event)]; }).map(function (r) {
      var cmd = Array.isArray(r.command) ? r.command.map(str) : str(r.command);
      var t = Number(r.timeout);
      return { id: str(r.id), name: str(r.name) || known[str(r.event)].name, event: str(r.event), match: str(r.match), command: cmd,
               timeout: t >= 1 && t <= 300 ? t : 30, required: r.required === true && known[str(r.event)].kind === 'gate',
               enabled: r.enabled !== false, last: r.last && typeof r.last === 'object' ? r.last : null };
    });
    // 现成的例子（脚本在程序文件夹的 examples/hooks/）：设置页"从例子开始"里列出来
    var examples = (Array.isArray(d.examples) ? d.examples : []).filter(function (e) { return e && known[str(e.event)] && str(e.command); }).map(function (e) {
      return { name: str(e.name) || known[str(e.event)].name, event: str(e.event), match: str(e.match), command: str(e.command),
               required: e.required === true && known[str(e.event)].kind === 'gate', about: str(e.about) };
    });
    return { enabled: d.enabled !== false, rules: rules, problems: strList(d.problems), events: events, eventById: known,
             logFile: str(d.log_file), examples: examples };
  }

  /** 命令显示成字：一条命令原样显示；[程序, 参数…] 的列表显示成 JSON。 */
  function hookCommandText(cmd) {
    return Array.isArray(cmd) ? JSON.stringify(cmd) : str(cmd);
  }

  /** 表单里填的命令变回要保存的：写成 ["程序", "参数"] 的按列表（不经过 shell），其余按一条命令。返回 {command} 或 {error}。 */
  function parseHookCommand(text) {
    var t = str(text).trim();
    if (!t) return { error: '请填写命令。' };
    if (t.charAt(0) === '[') {
      var a = null;
      try { a = JSON.parse(t); } catch (e) { a = null; }
      if (Array.isArray(a)) {
        if (!a.length || !a.every(function (x) { return typeof x === 'string'; }) || !a[0].trim()) return { error: '写成列表时，每一项都要是带引号的字符串，第一项是要运行的程序。' };
        return { command: a };
      }
    }
    if (t.length > 2000) return { error: '命令太长了（最多 2000 个字符）。长的逻辑请写成脚本文件，这里只填怎么运行它。' };
    return { command: t };
  }

  /** 一条钩子"时机"那几个字：工具执行之前 · run_python。 */
  function hookWhenText(rule, eventById) {
    rule = rule || {};
    var ev = (eventById || {})[rule.event];
    return (ev ? ev.name : str(rule.event)) + (rule.match && ev && ev.match ? ' · ' + rule.match : '');
  }

  /** 一条钩子最近一次的结果：{text, tone}。tone：ok / warn / bad / none。 */
  function hookLastText(last, nowMs) {
    if (!last || typeof last !== 'object') return { text: '还没有运行过', tone: 'none' };
    var word = HOOK_OUTCOME[last.outcome] || str(last.outcome) || '运行过';
    var detail = str(last.detail).trim();
    var ms = Number(last.ms);
    var bits = [word + (detail && last.outcome !== 'ok' ? '：' + clip(detail, 80) : '')];
    if (ms >= 0 && isFinite(ms)) bits.push(ms >= 1000 ? (Math.round(ms / 100) / 10) + ' 秒' : Math.round(ms) + ' 毫秒');
    var when = relativeTime(Number(last.ts) || 0, nowMs);
    if (when) bits.push(when);
    return { text: bits.join(' · '), tone: last.outcome === 'error' ? 'bad' : last.outcome === 'deny' || last.outcome === 'ask' ? 'warn' : 'ok' };
  }

  /** 试一下的结果说成一句话。 */
  function hookTestText(r) {
    r = r && typeof r === 'object' ? r : {};
    var o = str(r.outcome);
    if (o === 'deny') return '会拦下：' + (str(r.reason) || '没有说明原因');
    if (o === 'ask') return '会要求先问你' + (r.reason ? '：' + str(r.reason) : '');
    if (o === 'error') return '钩子自己出错了：' + (str(r.error) || '退出码 ' + str(r.code));
    if (o === 'context') return '通过，并且会给模型补充一段话';
    return '通过';
  }

  /** 批准卡片上的一句话：这一步本来不用问，是哪条钩子要求问的。 */
  function hookNote(hook) {
    hook = hook || {};
    var name = str(hook.name).trim(), reason = str(hook.reason).trim();
    return '钩子' + (name ? '「' + name + '」' : '') + '要求这一步先问你' + (reason ? '：' + clip(reason, 200) : '。');
  }

  /** 保存时交给后端的一条（去掉界面自己加的 last）。 */
  function hookRuleBody(r) {
    r = r || {};
    var b = { name: str(r.name).trim(), event: str(r.event), match: str(r.match).trim(),
              command: Array.isArray(r.command) ? r.command.slice() : str(r.command), timeout: Number(r.timeout) || 30,
              required: r.required === true, enabled: r.enabled !== false };
    if (r.id) b.id = str(r.id);
    return b;
  }

  // 轨迹只用同一轮的公开字段。摘要可用于排查，不包含路径、会话编号、输入和工具原文。
  var TRACE_VERBS = {
    user_message: '收到任务', steer: '补充要求', model: '模型返回', local: '本地处理', image_observation: '核对图片',
    split: '自动分组', approval: '申请批准', decision: '审批决定', tool: '工具操作', artifact: '生成文件',
    retry: '准备重试', run_continued: '继续运行', summary: '整理上下文', coverage: '文件有待核对',
    incomplete: '交付仍有缺口', status: '任务状态', error: '运行出错', question: '等待员工处理',
    answer: '收到答复', loop_guard: '拦截重复操作'
  };
  var TRACE_STATES = {
    done: '已返回', failed: '失败', paused: '已暂停', running: '执行中', awaiting: '等待审批',
    requested: '已申请', approved: '已批准', denied: '未获批准', voided: '已作废', skipped: '未压缩',
    missing: '无回执', recorded: '结果已保存', unknown: '结果未知', cancelled: '已取消'
  };
  function traceState(r) {
    if (!r.state) return '';
    if (r.kind === 'status') return r.state === 'done' ? '本轮结束' : statusText(r.state);
    if (r.kind === 'summary' && r.state === 'done') return '已保存';
    if (r.kind === 'tool' && r.code === 'unknown_result') return '结果未知';
    if (r.kind === 'tool' && r.code === 'committed_unverified') return '已写出，待核对';
    if (r.kind === 'tool' && (r.code === 'timeout' || r.code === 'office_timeout')) return '超时';
    return TRACE_STATES[r.state] || '';
  }
  function traceLabel(r) {
    if (r.kind === 'user_message' && r.group) return '接收分工';
    if (r.kind === 'tool' && r.tool === 'spawn_agent') return '分派工作';
    if (r.kind === 'tool' && Object.prototype.hasOwnProperty.call(TOOLS, r.tool)) return TOOLS[r.tool][0];
    return TRACE_VERBS[r.kind] || '事件';
  }
  function traceRows(rows, filter, query, group) {
    var q = str(query).toLowerCase().trim();
    return rows.filter(function (r) {
      if (group && r.group !== group) return false;
      if (filter === 'attention' && !r.attention) return false;
      if (filter === 'approval' && r.kind !== 'approval' && r.kind !== 'decision') return false;
      if (filter === 'tool' && r.kind !== 'tool') return false;
      if (filter === 'model' && ['model','summary','retry','image_observation'].indexOf(r.kind) < 0) return false;
      if (!q) return true;
      return [r.tool, r.name, traceLabel(r), traceState(r), r.http || '', r.code || '',
        r.batch ? '同批并发读取' : '', r.nested ? '组合调用' : '', r.group ? '第 ' + r.group + ' 组' : '主任务']
        .join(' ').toLowerCase().indexOf(q) >= 0;
    });
  }
  function traceNumbers(d) {
    var e = d.events || [], f = d.files || [], g = d.groups || [];
    return {
      tools: e.filter(function (r) { return r.kind === 'tool'; }).length,
      unknown: e.filter(function (r) { return r.kind === 'tool' && (r.state === 'unknown' || r.state === 'missing'); }).length,
      retries: e.filter(function (r) { return r.kind === 'retry'; }).length,
      summaries: e.filter(function (r) { return r.kind === 'summary' && r.state === 'done'; }).length,
      alerts: e.filter(function (r) { return r.attention; }).length,
      files: f.length, gaps: f.filter(function (r) { return r.gap; }).length,
      groups: Math.max(d.planned_groups || 0, g.length),
      finishedGroups: g.filter(function (r) { return r.status === 'done'; }).length
    };
  }
  function traceAdvice(d) {
    var n = traceNumbers(d), parts = [];
    if (!d.current) parts.push('正在查看历史轮次。');
    if (n.unknown) parts.push('有 ' + n.unknown + ' 次操作结果未知，请先核对现场，避免重复执行。');
    if (d.current) {
      if (d.status === 'waiting_input') parts.push('请回原任务卡回答问题或确认接管结果。');
      if (d.pending) parts.push('还有 ' + d.pending + ' 项审批，请回原任务卡处理。');
      if (d.status === 'paused') parts.push('当前已暂停，回到对话输入“继续”才能接着做。');
      if (d.queue) parts.push('已保留 ' + d.queue + ' 条排队消息。');
      if (d.status === 'running' && !n.unknown && !d.pending) parts.push('执行中，分组交回后才会计入主任务的读取记录。');
    }
    if (n.gaps && (!d.current || d.status !== 'running')) parts.push('有 ' + n.gaps + ' 项读取记录待核对。');
    return parts.join('');
  }
  function traceDigest(d) {
    var n = traceNumbers(d);
    return ['CompanyAgent · 本轮排查摘要',
      '工具记录 ' + n.tools + '，结果未知 ' + n.unknown + '，重试 ' + n.retries + '，保存摘要 ' + n.summaries,
      '文件记录 ' + n.files + '，待核对 ' + n.gaps + '，已结束分组 ' + n.finishedGroups + '/' + n.groups,
      '待审批 ' + (d.pending || 0) + '，排队 ' + (d.queue || 0) + '，需关注的事件 ' + n.alerts].join('\n');
  }

  var Pure = {
    traceRows: traceRows, traceAdvice: traceAdvice, traceDigest: traceDigest, traceNumbers: traceNumbers,
    escapeHtml: escapeHtml, unescapeHtml: unescapeHtml, safeUrl: safeUrl, stripThink: stripThink,
    splitFrames: splitFrames, webQueue: webQueue, bindWebPointer: bindWebPointer, openHumanCheck: openHumanCheck, humanCheckDone: humanCheckDone,
    sendHandoffAnswer: sendHandoffAnswer, pickedHandoff: pickedHandoff,
    modeCompare: modeCompare, takeoverState: takeoverState, takeoverWords: takeoverWords, skillInstallOf: skillInstallOf, skillNames: skillNames, skillSearchOf: skillSearchOf, countText: countText, tokenUsageText: tokenUsageText, notifyFor: notifyFor, versionFiles: versionFiles, versionRows: versionRows, forkToast: forkToast, endpointRows: endpointRows, webErrText: webErrText, busyMode: busyMode, handoffWords: handoffWords, limitValue: limitValue, hostLines: hostLines, limitChoices: limitChoices,
    normalizeQueue: normalizeQueue, queueLine: queueLine, queueHead: queueHead, queueHeld: queueHeld, stepTiming: stepTiming, busyHint: busyHint,
    normalizeHooks: normalizeHooks, hookCommandText: hookCommandText, parseHookCommand: parseHookCommand, hookWhenText: hookWhenText,
    hookLastText: hookLastText, hookTestText: hookTestText, hookNote: hookNote, hookRuleBody: hookRuleBody,
    renderInline: renderInline, renderMarkdown: renderMarkdown,
    toolInfo: toolInfo, riskLabel: riskLabel, parseArgs: parseArgs, clip: clip, fileApprovalNote: fileApprovalNote,
    statusText: statusText, modelWaitText: modelWaitText, needsAttention: needsAttention, isActive: isActive,
    newView: newView, reduceEvent: reduceEvent, applyPending: applyPending, buildView: buildView, attention: attention,
    applyListEvent: applyListEvent, groupTemplates: groupTemplates,
    formatTime: formatTime, relativeTime: relativeTime, groupSessions: groupSessions, listTime: listTime,
    formatElapsed: formatElapsed, greeting: greeting, formatSize: formatSize, fileName: fileName, prettyResult: prettyResult,
    matchScore: matchScore, filterCommands: filterCommands, tokenFrom: tokenFrom, apiUrl: apiUrl,
    resample: resample, encodeWav: encodeWav, concatSamples: concatSamples, insertAtCursor: insertAtCursor,
    formatDuration: formatDuration, meterLevel: meterLevel, micErrorKind: micErrorKind, httpErrorKind: httpErrorKind,
    voiceError: voiceError, isVoiceShortcut: isVoiceShortcut, kernelLabel: kernelLabel,
    shortcutOf: shortcutOf, shortcutList: shortcutList, soleApproval: soleApproval,
    originLabel: originLabel, targetLabel: targetLabel, memoryNoteText: memoryNoteText, usageText: usageText, usagePct: usagePct,
    shortDate: shortDate, normalizeMemories: normalizeMemories, describeLog: describeLog, normalizeLog: normalizeLog,
    normalizeSkills: normalizeSkills, searchQuery: searchQuery, normalizeHits: normalizeHits, highlightParts: highlightParts,
    searchStatusText: searchStatusText,
    apiErrorMessage: apiErrorMessage, dispositionName: dispositionName, exportUrl: exportUrl, MISSING_API: MISSING_API,
    isStep: isStep, foldSteps: foldSteps, groupTimeline: groupTimeline, normalizeFiles: normalizeFiles, attachState: attachState,
    sendMode: sendMode, defaultWorkspaceId: defaultWorkspaceId, startWorkspace: startWorkspace, folderList: folderList,
    pickSuggestions: pickSuggestions, isFileDrag: isFileDrag, uploadErrorText: uploadErrorText, uploadUrl: uploadUrl,
    splitFiles: splitFiles, attachmentPlan: attachmentPlan, uploadLimit: uploadLimit, tooBigText: tooBigText,
    samePath: samePath, needsOnboard: needsOnboard,
    stepsSig: stepsSig, filesSig: filesSig,
    normalizeModes: normalizeModes, pickMode: pickMode, sessionMode: sessionMode, sessionsForMode: sessionsForMode,
    parseHash: parseHash, buildHash: buildHash, withMode: withMode, navItems: navItems,
    splitCites: splitCites, stripCode: stripCode, citedNums: citedNums, basisText: basisText, normVia: normVia, viaLabel: viaLabel,
    normKbHit: normKbHit, collectHits: collectHits, citedSources: citedSources, hitWhere: hitWhere,
    hitBadges: hitBadges, newerText: newerText, normGrounding: normGrounding, groundingMissCount: groundingMissCount,
    basisParts: basisParts, citeWarn: citeWarn, normFeedback: normFeedback, withDepth: withDepth,
    normLibrary: normLibrary, normalizeLibraries: normalizeLibraries, applyKbProgress: applyKbProgress,
    libraryStateText: libraryStateText, scopeText: scopeText, toggleScope: toggleScope, kbStatusText: kbStatusText,
    docStatusText: docStatusText, docKindText: docKindText, filterDocs: filterDocs, matchLibraries: matchLibraries,
    normEmbedding: normEmbedding, kbEngineText: kbEngineText, embeddingLine: embeddingLine,
    langText: langText, normCards: normCards, cardStatsText: cardStatsText, cardsReason: cardsReason, cardsBusy: cardsBusy, applyKbCards: applyKbCards, summaryByText: summaryByText,
    normDoc: normDoc, summaryLine: summaryLine, normCard: normCard, cardStateText: cardStateText, addTag: addTag, removeTag: removeTag,
    normLibTags: normLibTags, mergeTags: mergeTags, normScope: normScope, scopeEmpty: scopeEmpty, scopeBody: scopeBody, toggleIn: toggleIn,
    scopeChips: scopeChips, scopeLabel: scopeLabel, hashQuery: hashQuery, workspaceQuery: workspaceQuery, dropHashToken: dropHashToken, searchDocs: searchDocs,
    parseTplSlot: parseTplSlot, parseTplParams: parseTplParams, normTplParams: normTplParams, tplParams: tplParams, renderTpl: renderTpl,
    tplMissing: tplMissing, tplTypeText: tplTypeText, tplSourceText: tplSourceText, tplSlotProblems: tplSlotProblems, tplParamsText: tplParamsText,
    gapReasonText: gapReasonText, normGap: normGap, normGaps: normGaps, answerUseText: answerUseText, parseExpect: parseExpect,
    normEval: normEval, normEvalRun: normEvalRun, evalPct: evalPct, evalCompare: evalCompare, deltaText: deltaText, evalModeText: evalModeText,
    toolsetName: toolsetName, normToolset: normToolset, toolsetLine: toolsetLine, TOOLSET_CACHE: TOOLSET_CACHE,
    isLocked: isLocked, lockedUnder: lockedUnder, settingKeyText: settingKeyText, normShared: normShared, sharedStateText: sharedStateText, sharedLibText: sharedLibText,
    SLASH_COMMANDS: SLASH_COMMANDS, parseSlash: parseSlash, slashAvailable: slashAvailable, slashCommands: slashCommands,
    filterSlash: filterSlash, findSlash: findSlash, resolveSlash: resolveSlash, slashFill: slashFill, messageBody: messageBody,
    skillNoteText: skillNoteText, skillKind: skillKind, skillUsageText: skillUsageText, channelsSummary: channelsSummary, channelState: channelState,
    matchMode: matchMode, matchTheme: matchTheme, compactText: compactText, kTokens: kTokens, summaryHead: summaryHead,
    summaryStats: summaryStats, compactLiveText: compactLiveText,
    groupNum: groupNum, statusRows: statusRows,
    normalizeCaps: normalizeCaps, capsFromError: capsFromError, featureGate: featureGate, modelRows: modelRows,
    contextHint: contextHint, windowText: windowText, modelFacts: modelFacts, needsModel: needsModel, sizeField: sizeField, contextFrom: contextFrom, modelChoices: modelChoices, endpointsToSave: endpointsToSave, modelPresets: modelPresets, isPrivateUrl: isPrivateUrl, newEndpoint: newEndpoint, SETTINGS_GROUPS: settingsGroups(), settingsSummary: settingsSummary,
    bgState: bgState, fitSize: fitSize, viaText: viaText, featureLines: featureLines, normalizeDomain: normalizeDomain, addDomain: addDomain,
    displayOf: displayOf, mergeDisplay: mergeDisplay, stepText: stepText, alwaysOption: alwaysOption,
    UPLOAD_MISSING: UPLOAD_MISSING,
    VOICE_RATE: VOICE_RATE, SILENCE_PEAK: SILENCE_PEAK
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = Pure;
  if (typeof window === 'undefined' || typeof document === 'undefined') return;

  /* ================================================================
   * 二、界面
   * ================================================================ */

  var MODES = [
    { id: 'manual', label: '每步都问', desc: '主任务默认逐步确认，包括读取文件。已授权的工具和无风险操作可直接执行。' },
    { id: 'auto', label: '自动', desc: '默认可在工作区读取、新建和做普通网页操作。读写工作区外文件、覆盖、执行代码或对外提交前先询问。' },
    { id: 'full', label: '全放行', desc: '不弹确认，一直做完。可直接读工作区外的文件、另存到允许的目录、执行代码和对外提交。'
      + '删你的文件、改原件、个人 Chrome 提交：你说了才做。凭据仍受保护。' }
  ];

  var PAGES = {
    kb: { title: '资料', sub: '导入后，Agent 能检索这些文档，回答时会注明出处。' },
    memory: { title: '记忆', sub: 'Agent 每次开始对话时会读这些内容。不对的可以改，不要的可以删。' },
    schedule: { title: '定时', sub: '到点自动新开一个对话去做。结果在对话列表里看。' },
    skills: { title: '技能', sub: '技能是做某类事的固定做法。遇到对应的事情，Agent 会先读说明再动手。' },
    settings: { title: '设置', sub: '管理外观、模型、权限和工作区。' }
  };

  var S = {
    token: '',
    info: {},
    workspaces: [],
    wsId: null,
    sessions: [],
    sid: null,
    view: null,
    loading: false,
    taskLoad: null,
    buffer: [],
    route: 'home',
    templates: [],
    tplRole: 0,
    lastSeq: 0,
    es: null,
    esFails: 0,
    esTimer: null,
    rendered: {},      // key → {el, v, dep}
    open: {},          // 展开的步骤
    images: { home: [], composer: [] },
    files: { home: [], composer: [] },   // 输入框上方的附件 {name, size, state: uploading|done|error, path, error, file, ws}
    draftKey: { home: '', composer: '' },
    defaultWs: null,    // 默认空间的编号；旧版后端没有时是 null
    rightOpen: false,   // 宽屏时右栏（计划与成品）是否打开，默认收起
    tplMore: false,     // 新对话页是否展开了全部示例
    picking: false,     // 系统的"选择文件夹"窗口正开着
    noPicker: false,    // 这台机器弹不了选择窗口，直接用手工表单
    uploadMissing: false, // 后端没有上传接口
    busy: {},
    stopping: Object.create(null),  // 每个会话单独等后端退出。切换对话时仍能停止别的任务。
    preview: null,
    dirty: {},
    rafPending: false,
    lastRenderError: 0,
    unknownSeen: {},
    rightSig: null,
    bannerSig: null,
    memUndo: {},       // 记忆改动编号 → {state: busy|done|error, msg}，时间线和记忆页共用
    suggestSent: {},   // 已经点过"存成技能"的提示
    skillUndo: {},     // 自己学的技能提示条：撤掉了没有（版本 27）
    caps: null,        // GET /api/capabilities 整理后的结果；老后端没有这个接口时是 {missing: true}，还没取到是 null
    modes: [],         // 两种工作模式（/api/state 的 modes 整理后）；老后端是 []，界面一切照旧
    mode: '',          // 当前模式 id；老后端是 ''
    tplBy: {},         // 模式 → 建议（模板）
    libs: null,        // 资料库列表（normalizeLibraries）；还没取是 null；老后端没有接口时是 []，libsMissing 为真
    libsMissing: false,
    libsAt: 0,
    scope: [],         // 新对话页选中的资料库；空表示全部
    scopeDocs: [],     // 新对话页"指定文件"选中的文档编号（第 2.4 节）
    scopeTags: [],     // 新对话页按标签选的范围
    docNames: {},      // 文档编号 → 文件名（范围小标签上显示用）
    shared: null,      // GET /api/shared 整理后的结果；老后端是 {missing: true}
    sharedAt: 0,
    tplForm: { home: null, composer: null },   // 输入框上方展开的模板表单 {tpl, params, values, errors}
    deep: { home: false, composer: false },   // "深入研究"开关，发完一条自动关
    srcFocus: 0,       // 来源面板里定位到的编号
    kbLive: null,      // 知识库页收进度事件的回调
    lastKbEvent: 0,
    search: { q: '', seq: 0, timer: null, loading: false, hits: null, note: '', error: '', ws: null }
  };

  function $(id) { return document.getElementById(id); }

  /** 建元素。文字一律走 textContent；不提供任何写 HTML 的入口。 */
  function h(tag, attrs) {
    var el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === undefined || v === null || v === false) return;
        if (k === 'class') el.className = v;
        else if (k === 'text') el.textContent = str(v);
        else if (k === 'on') Object.keys(v).forEach(function (ev) { el.addEventListener(ev, guard(v[ev])); });
        else if (k === 'dataset') Object.keys(v).forEach(function (d) { el.dataset[d] = v[d]; });
        else if (k === 'hidden') el.hidden = !!v;
        else if (k === 'disabled') el.disabled = !!v;
        else if (k === 'value') el.value = v;
        else if (k === 'checked') el.checked = !!v;
        else el.setAttribute(k, v === true ? '' : String(v));
      });
    }
    for (var i = 2; i < arguments.length; i++) append(el, arguments[i]);
    return el;
  }

  function append(el, c) {
    if (c === null || c === undefined || c === false) return;
    if (Array.isArray(c)) { c.forEach(function (x) { append(el, x); }); return; }
    el.appendChild(typeof c === 'object' && c.nodeType ? c : document.createTextNode(str(c)));
  }

  function clear(el) { if (el) while (el.firstChild) el.removeChild(el.firstChild); return el; }
  function show(el, yes) { if (el) el.hidden = !yes; }
  function setText(el, t) { if (el) el.textContent = str(t); }

  /** 唯一使用 innerHTML 的地方：内容来自 renderMarkdown，已经全部转义。 */
  function setMarkdown(el, text) {
    if (!el) return el;
    el.innerHTML = renderMarkdown(text);
    var links = el.querySelectorAll('a');
    for (var i = 0; i < links.length; i++) {
      if (!safeUrl(links[i].getAttribute('href') || '')) { links[i].removeAttribute('href'); }
      links[i].setAttribute('target', '_blank');
      links[i].setAttribute('rel', 'noopener noreferrer');
    }
    return el;
  }

  /* ---------------- 出错提示 ---------------- */

  /** 顶部暂停条和底部队列都可换行。让通知跟随两者之间的可用区域。 */
  function bindToastBounds() {
    var host = $('toasts'), area = $('timeline-wrap');
    if (!host || !area || typeof ResizeObserver === 'undefined') return;
    var observer = new ResizeObserver(function () {
      var rect = area.getBoundingClientRect();
      if (!rect.width) {
        host.style.removeProperty('--notice-top');
        host.style.removeProperty('--notice-space');
        host.classList.remove('short-stack');
        return;
      }
      host.style.setProperty('--notice-top', Math.ceil(rect.top + 6) + 'px');
      host.style.setProperty('--notice-space', Math.max(48, Math.floor(rect.height - 12)) + 'px');
      host.classList.toggle('short-stack', rect.height < 210);
    });
    observer.observe(area);
    if ($('task-banner')) observer.observe($('task-banner'));
  }

  function toast(msg, kind, action, owner) {
    var box = $('toasts');
    if (!box) return;
    var el = h('div', { class: 'toast toast-' + (kind || 'error'), role: kind === 'info' ? 'status' : 'alert' },
      h('span', { class: 'toast-text', text: msg }));
    if (action) {
      el.appendChild(h('button', { class: 'btn btn-sm', type: 'button', text: action.label,
        on: { click: function () { remove(); return action.run(); } } }));
    }
    el.appendChild(h('button', { class: 'toast-x', type: 'button', 'aria-label': '关闭', text: '×', on: { click: function () { remove(); } } }));
    var leaving = false;
    function remove() {
      if (!el.parentNode || leaving) return;
      if (!motionOK()) { el.parentNode.removeChild(el); return; }
      leaving = true;                                   // 版本 40：先淡出（样式里的 is-leaving），再摘掉
      el.classList.add('is-leaving');
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 110);
    }
    if (owner) owner.dismiss = remove;
    box.appendChild(el);
    while (box.children.length > 4) box.removeChild(box.firstChild);
    setTimeout(remove, kind === 'info' ? 5000 : 9000);
  }

  /** 一直显示的提示（等系统窗口时用），返回关掉它的函数。 */
  function pickNote(msg) {
    var box = $('toasts');
    if (!box) return function () {};
    var el = h('div', { class: 'toast toast-info', role: 'status' }, h('span', { class: 'toast-text', text: msg }));
    box.appendChild(el);
    return function () { if (el.parentNode) el.parentNode.removeChild(el); };
  }

  /** 包一层：异常变成界面提示，不让页面卡死。 */
  function guard(fn) {
    return function () {
      try {
        var r = fn.apply(this, arguments);
        if (r && typeof r.then === 'function') r.then(null, report);
        return r;
      } catch (e) { report(e); }
    };
  }

  function report(e) {
    if (window.console) console.error(e);
    toast((e && e.message) || String(e) || '出了点问题');
  }

  /* ---------------- 接口 ---------------- */

  function api(method, path, body, signal, approvalAtSubmit) {
    var opt = { method: method, headers: { 'X-Token': S.token }, cache: 'no-store' };
    if (signal) opt.signal = signal;
    if (method === 'POST' && S.info.approval_mode && /^\/api\/(?:sessions|actions|settings)(?:\/|$)/.test(path)) {
      opt.headers['X-Approval-Mode'] = approvalAtSubmit || S.info.approval_mode;
    }
    if (body !== undefined) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
    return fetch(path, opt).then(function (r) {
      return r.text().then(function (txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
        if (!r.ok) {
          var msg = apiErrorMessage(r.status, data);
          var err = new Error(msg);
          err.status = r.status;
          err.code = data && data.code ? str(data.code) : '';
          err.data = data;
          if (err.code === 'approval_changed' || err.code === 'models_changed') refreshSettings();
          err.missing = msg === MISSING_API;   // 程序还是旧版本，没有这个接口
          throw err;
        }
        return data;
      });
    }, function () {
      throw new Error('连不上 Agent 程序。它可能已经关闭，请重新运行启动脚本。');
    });
  }

  function ws() {
    for (var i = 0; i < S.workspaces.length; i++) if (S.workspaces[i].id === S.wsId) return S.workspaces[i];
    return null;
  }

  function fileUrl(path, download, version) {
    return apiUrl('/api/file', { workspace: S.wsId, path: path, version: version, download: download ? 1 : '', t: S.token });
  }

  function fileDownload(path, version, cls, body) {
    var name = fileName(path), url = fileUrl(path, true, version);
    return h('a', { class: cls, href: url, download: name, title: '下载 ' + name, 'aria-label': '下载 ' + name,
      on: { click: function (e) {
        if (!version) return;
        e.preventDefault();
        return fetchDownload(url, name);
      } } }, body);
  }

  /**
   * "打开"：用这台电脑上的程序打开工作区里的文件（Word 文件用 Word 开），和在文件夹里双击一样（版本 40，agent/sysopen.py）。
   * reveal 为真：不打开，在文件夹里把它指出来。程序、脚本这类文件后端不直接打开，也是在文件夹里指出来，这里把那句话告诉人。
   */
  function openInSystem(path, reveal) {
    var key = 'sys-' + path;
    if (S.busy[key]) return;
    S.busy[key] = true;
    return api('POST', '/api/open', { workspace: S.wsId, path: path, reveal: !!reveal }).then(function (r) {
      delete S.busy[key];
      if (r && r.note) toast(r.note, 'info');
    }, function (err) {
      delete S.busy[key];
      throw err;
    });
  }

  /** 预览里看的是不是这个文件现在的样子（不是以前的某一版）。"打开"开的是工作区里现在的文件，看旧版时不给。 */
  function previewIsCurrent(p) {
    if (!p || !p.path || p.kind === 'part') return false;
    if (!p.version) return true;
    var vers = S.view && S.view.artifacts && S.view.artifacts[p.path];
    return !vers || !vers.length || vers[vers.length - 1].version === p.version;
  }

  function fileOpenSys(path, cls, body) {
    var name = fileName(path);
    return h('button', { class: cls, type: 'button', title: '用电脑上的程序打开 ' + name + '（按住 Shift 点：在文件夹里显示）',
      'aria-label': '用电脑上的程序打开 ' + name,
      on: { click: function (e) { return openInSystem(path, !!(e && e.shiftKey)); } } }, body);
  }

  /* ---------------- 启动 ---------------- */

  function boot() {
    var t = tokenFrom(location.search);
    try {
      if (t) sessionStorage.setItem('ca.token', t);
      else t = sessionStorage.getItem('ca.token') || '';
    } catch (e) { /* 隐私模式下 sessionStorage 可能不可用 */ }
    if (location.search.indexOf('t=') >= 0 && history.replaceState) {
      var rest = location.search.replace(/^\?/, '').split('&').filter(function (kv) { return kv && kv.indexOf('t=') !== 0; });
      history.replaceState(null, '', location.pathname + (rest.length ? '?' + rest.join('&') : '') + location.hash);
    }
    if (!t) { noToken(); return; }
    S.token = t;
    try { S.rightOpen = localStorage.getItem('ca.right') === '1'; } catch (e) { S.rightOpen = false; }
    bindStatic();
    loadState().then(function () {
      show($('boot'), false);
      show($('app'), true);
      connectEvents();
      loadCaps();
      loadTemplates();
      syncTheme();
      route();
    }, function (e) {
      if (e && e.status === 403) { noToken(); return; }
      var b = $('boot');
      clear(b);
      append(b, [h('p', { text: (e && e.message) || '连不上 Agent 程序。' }),
        h('button', { class: 'btn', type: 'button', text: '重试', on: { click: function () { location.reload(); } } })]);
    });
  }

  function noToken() {
    show($('boot'), false);
    show($('app'), false);
    show($('no-token'), true);
  }

  function loadState() {
    return api('GET', '/api/state').then(function (info) {
      S.info = info || {};
      S.workspaces = Array.isArray(S.info.workspaces) ? S.info.workspaces : [];
      if (typeof S.info.last_seq === 'number' && S.lastSeq === 0) S.lastSeq = S.info.last_seq;
      var saved = '';
      try { saved = localStorage.getItem('ca.ws') || ''; } catch (e) { saved = ''; }
      S.defaultWs = defaultWorkspaceId(S.info, S.workspaces);
      if (!S.wsId || !ws()) S.wsId = startWorkspace(S.info, S.workspaces, saved);
      // 工作模式：地址里写了就用它；空地址用上次记住的；别的不带模式的地址算 CariAi（对话的地址打开后跟着对话走）
      S.modes = normalizeModes(S.info);
      S.busyInput = busyMode(S.info.busy_input);
      if (S.modes.length && !S.mode) {
        var hr = parseHash(location.hash), savedMode = '';
        try { savedMode = localStorage.getItem('ca.mode') || ''; } catch (e) { savedMode = ''; }
        var blank = !location.hash || location.hash === '#' || location.hash === '#/';
        S.mode = pickMode(S.modes, hr.mode || (blank || /^task\//.test(hr.path) ? savedMode : 'cariai'), savedMode);
        if (blank && S.mode === 'hspace' && history.replaceState) history.replaceState(null, '', location.pathname + location.search + '#/hspace');
      } else if (!S.modes.length) S.mode = '';
      renderModeSwitch();
      renderNav();
      renderWorkspace();
      renderModeButtons();
      return S.wsId ? loadSessions() : null;
    });
  }

  /** 取模型能力和功能状态。不阻塞启动，失败了也不提示（老后端没有这个接口时什么都不显示）。 */
  var capsReq = null;
  function loadCaps() {
    if (capsReq) return capsReq;
    capsReq = api('GET', '/api/capabilities').then(function (d) {
      S.caps = normalizeCaps(d);
    }, function (e) {
      S.caps = capsFromError(e) || S.caps;
    }).then(function () {
      capsReq = null;
      if (S.route === 'home' && S.mode === 'hspace') renderHomeKb();   // 状态行里的"现在用关键词检索"来自这里
      return S.caps;
    });
    return capsReq;
  }

  /** 某个功能现在能不能用（featureGate 的包装）。 */
  function gate(id) { return featureGate(S.caps, S.info && S.info.features, id); }

  /** 功能不可用时要说的话：后端的原话；后端没给（只从 /api/state 知道不可用）时说功能名。 */
  function gateText(g, fallbackName) {
    return g.reason || ('「' + (g.name || fallbackName) + '」现在不能用。');
  }

  function loadSessions() {
    if (!S.wsId) { S.sessions = []; renderTaskList(); return Promise.resolve(); }
    var want = S.wsId, wantMode = S.mode;
    return api('GET', apiUrl('/api/sessions', { workspace: want, mode: wantMode })).then(function (list) {
      if (want !== S.wsId || wantMode !== S.mode) return;
      S.listLoading = false;
      S.sessions = Array.isArray(list) ? list : (list && Array.isArray(list.sessions) ? list.sessions : []);
      renderTaskList();
      updateDocTitle();
    });
  }

  var listTimer = null;
  function refreshListSoon() {
    if (listTimer) return;
    listTimer = setTimeout(function () { listTimer = null; loadSessions().then(null, function () {}); }, 600);
  }

  function loadTemplates() {
    var m = S.mode;
    if (S.tplBy[m]) { S.templates = S.tplBy[m]; renderTemplates(); return Promise.resolve(); }
    S.templates = [];
    renderTemplates();
    return api('GET', apiUrl('/api/templates', { mode: m })).then(function (list) {
      // 老后端不认 mode，会把全部模板都给回来；按每项的 mode 再筛一遍（没写 mode 的算 CariAi）
      // 新后端（每项带 source）已经按模式筛好了，没写 mode 的两个模式都有，不再筛
      var arr = (Array.isArray(list) ? list : []).filter(function (t) { return !m || !t || t.source || (str(t.mode) || 'cariai') === m; });
      S.tplBy[m] = groupTemplates(arr);
      if (S.mode === m) { S.templates = S.tplBy[m]; renderTemplates(); refreshSlashCatalog(); }
    }, function () { if (S.mode === m) { S.templates = []; renderTemplates(); } });
  }

  /** 切到一个空间（默认空间或某个文件夹），然后去 hash 指的页面（默认是新对话）。 */
  function setWorkspace(id, hash) {
    hash = hash || '#/new';
    if (!id || id === S.wsId) { go(hash); return; }
    closeHash();
    S.wsId = id;
    try { localStorage.setItem('ca.ws', id); } catch (e) { /* 忽略 */ }
    S.sessions = [];
    resetSearch(true);
    renderWorkspace();
    renderTaskList();
    loadSessions().then(null, report);
    go(hash);
  }

  /* ---------------- 路由 ----------------
   * #/new 新任务 · #/task/<id> 任务 · #/kb #/memory #/schedule #/skills #/settings · #/add 添加文件夹
   */

  function go(hash) {
    // 没写模式的地址补上当前模式（对话的地址按对话自己的模式补）
    var m = /^#\/task\/([^\/]+)/.exec(hash);
    if (S.modes.length) hash = withMode(hash, S.mode, m ? knownSessionMode(decodeURIComponent(m[1])) : '');
    if (location.hash === hash) route();
    else location.hash = hash;
  }

  /** 侧栏里有这个对话就知道它的模式；不知道时返回 ''。 */
  function knownSessionMode(sid) {
    var s = S.sessions.filter(function (x) { return x.id === sid; })[0];
    return s ? sessionMode(s) : (S.view && S.view.sid === sid && S.view.mode ? S.view.mode : '');
  }

  function taskHref(sid, mode) {
    return S.modes.length ? buildHash(mode || knownSessionMode(sid), 'task/' + encodeURIComponent(sid)) : '#/task/' + encodeURIComponent(sid);
  }

  function route() {
    closeDrawers();
    var hr = parseHash(location.hash);
    var hs = hr.path;
    var parts = hs.split('/');
    // 地址里的模式和现在的不一样（前进后退、点了另一个模式的链接）：跟着地址走。对话的地址等对话装载后再定
    if (S.modes.length) {
      var wantMode = hr.mode || (parts[0] === 'task' ? '' : 'cariai');
      if (wantMode && wantMode !== S.mode && findModeById(S.modes, wantMode)) applyMode(wantMode);
    }
    // 旧版后端没有默认空间：还是先选文件夹
    if (needsOnboard(S.workspaces, S.defaultWs) || (parts[0] === 'add' && S.defaultWs == null)) { showView('onboard'); renderOnboard(); return; }
    if (parts[0] === 'add') {
      // 有默认空间时不再有整屏的"添加文件夹"：回到新对话页，弹系统的选择窗口
      if (history.replaceState) history.replaceState(null, '', location.pathname + location.search + '#/new');
      leaveTask(); showView('home'); renderHome();
      return connectFolder();
    }
    if (parts[0] === 'task' && parts[1]) { openTask(decodeURIComponent(parts[1])); return; }
    if (PAGES[parts[0]]) {
      var parg = parts[1] ? decodeURIComponent(parts[1]) : '';
      // 版本 24：已经在设置页里，只是换一层（进某一类、回首页）：不重新取数据重画，交给设置页自己滑过去，填到一半的东西也不丢
      if (parts[0] === 'settings' && S.route === 'page' && S.pageName === 'settings' && S.settingsNav) { S.settingsNav(parg); return; }
      var fromPage = S.route === 'page' ? S.pageName : null;
      leaveTask(); showView('page');
      if (fromPage && fromPage !== parts[0]) enterView($('view-page'));
      renderPage(parts[0], parg); return;
    }
    leaveTask();
    showView('home');
    renderHome();
  }

  function showView(name) {
    // 切模式会先切换草稿，稍后才收到 hashchange。只关闭已经离开的输入框。
    if (name !== 'home') closeComposerOverlays('home');
    if (name !== 'task') closeComposerOverlays('composer');
    var changed = S.route !== name;
    S.route = name;
    ['onboard', 'home', 'task', 'page'].forEach(function (v) { show($('view-' + v), v === name); });
    // 版本 40：换了一页，新的一页淡入上移。从首页发出第一句时，输入框自己从中间落到底下，上面的对话淡入
    if (changed) {
      if (name === 'task' && dockComposer()) enterView($('timeline'));
      else enterView($('view-' + name));
      // 到了首页或对话页，光标直接进输入框：接着说话不用先点一下
      if (name === 'home' || name === 'task') setTimeout(function () { focusComposer('view'); }, 0);
    }
    document.body.classList.toggle('no-right', name !== 'task');
    applyRight();
    applyWeb();
    closeMenus();
    var navs = document.querySelectorAll('.nav-btn[data-view]');
    var hs = parseHash(location.hash).path.split('/')[0];
    for (var i = 0; i < navs.length; i++) {
      var on = name === 'page' && navs[i].getAttribute('data-view') === hs;
      if (on) navs[i].setAttribute('aria-current', 'page'); else navs[i].removeAttribute('aria-current');
    }
    var nt = $('new-task');
    if (nt) { if (name === 'home') nt.setAttribute('aria-current', 'page'); else nt.removeAttribute('aria-current'); }
    renderTaskList();
    updateDocTitle();
  }

  function leaveTask() {
    dismissResumeTip();
    SL.resumePick = null;
    S.sid = null;
    S.taskLoad = null;
    S.loading = false;
    S.buffer = [];
    applyWeb();
    S.view = null;
    S.preview = null;
    S.rightSig = null;
    S.bannerSig = null;
    S.rendered = {};
    S.tlLive = null;
    clear($('timeline'));
  }

  /* ---------------- 网页面板（docs/操控电脑.md 第 9 节） ----------------
   * 右边显示这个对话的标签页：画面是服务端推来的 MJPEG（<img> 直接放），点、滚、打字、地址栏都发给 /api/browser/*。
   * Agent 开始操作网页时自动打开（这个对话里你关过就不再自动开）；窄窗口时盖在上面，不自动开。
   */

  var WEB = { open: false, sid: null, state: null, closedFor: {}, acting: {}, avail: {}, n: 0, sizeSent: '',
              q: [], inflight: null, moveAt: 0, errAt: 0, stream: null, mjpeg: false };
  var BLANK_GIF = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';

  function webHere() { return S.route === 'task' && !!S.sid; }

  function setWebOpen(open, byUser) {
    WEB.open = !!open;
    if (S.sid && byUser) {
      if (open) delete WEB.closedFor[S.sid]; else WEB.closedFor[S.sid] = true;
    }
    applyWeb();
    if (open && byUser && isWide() === false) closeDrawers();
  }

  function applyWeb() {
    var on = WEB.open && webHere();
    document.body.classList.toggle('web-open', on);
    if (S.view && S.route === 'task') markDirty('task');      // 人机验证的卡片上"打开网页"按钮跟着变
    if (on && WEB.sid !== S.sid) webConnect(S.sid);
    else if (!on && WEB.sid) webDisconnect();
    renderWebToggle();
  }

  function renderWebToggle() {
    var b = $('btn-web-toggle');
    if (!b) return;
    var on = WEB.open && webHere();
    b.hidden = !(on || (S.sid && WEB.avail[S.sid]));
    b.setAttribute('aria-expanded', on ? 'true' : 'false');
    b.title = on ? '关闭网页面板' : '在右边看 Agent 操作的网页，也可以自己操作';
  }

  function webStreamUrl(sid) { return apiUrl('/api/browser/view', { session_id: sid, t: S.token, n: ++WEB.n }); }

  /** 能不能用 fetch 一帧一帧地读（老浏览器不行，就退回 <img> 直接放 MJPEG）。 */
  function canStreamFrames() {
    return typeof fetch === 'function' && typeof ReadableStream === 'function' && typeof Blob === 'function' &&
      typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function' && typeof Uint8Array === 'function';
  }

  /** 从字节流里切出完整的帧（每帧：4 字节长度 + JPEG；长度 0 是保活）。返回 {frames: [Uint8Array], rest}。 */
  function splitFrames(buf) {
    var out = [], off = 0;
    while (buf.length - off >= 4) {
      var n = ((buf[off] << 24) | (buf[off + 1] << 16) | (buf[off + 2] << 8) | buf[off + 3]) >>> 0;
      if (buf.length - off - 4 < n) break;
      if (n > 0) out.push(buf.subarray(off + 4, off + 4 + n));
      off += 4 + n;
    }
    return { frames: out, rest: buf.subarray(off) };
  }

  /** 画面：fetch 读帧，先在后台解好码再换上去；解码跟不上时只留最新的一帧（不会越积越慢）。 */
  function webStream(sid) {
    var img = $('wp-img');
    var ctl = typeof AbortController === 'function' ? new AbortController() : null;
    var st = { sid: sid, ctl: ctl, stop: false, busy: false, next: null, url: '', got: 0 };
    WEB.stream = st;
    function show(blob) {
      if (st.stop) return;
      if (st.busy) { st.next = blob; return; }
      st.busy = true;
      var url = URL.createObjectURL(blob), pre = new Image();
      function done(ok) {
        if (!st.stop && ok) {
          img.src = url;
          if (st.url) URL.revokeObjectURL(st.url);
          st.url = url;
        } else URL.revokeObjectURL(url);
        st.busy = false;
        if (st.next) { var b = st.next; st.next = null; show(b); }
      }
      pre.onload = function () { done(true); };
      pre.onerror = function () { done(false); };
      pre.src = url;
    }
    var opt = { headers: { 'X-Token': S.token }, cache: 'no-store' };
    if (ctl) opt.signal = ctl.signal;
    fetch(apiUrl('/api/browser/view', { session_id: sid, mode: 'frames', n: ++WEB.n }), opt).then(function (r) {
      if (!r.ok || !r.body || typeof r.body.getReader !== 'function') throw new Error('no-stream');
      var rd = r.body.getReader(), buf = new Uint8Array(0);
      function more() {
        return rd.read().then(function (x) {
          if (x.done || st.stop) throw new Error('ended');
          var v = x.value instanceof Uint8Array ? x.value : new Uint8Array(x.value);
          var b = new Uint8Array(buf.length + v.length);
          b.set(buf, 0); b.set(v, buf.length);
          var cut = splitFrames(b);
          buf = cut.rest.length ? new Uint8Array(cut.rest) : new Uint8Array(0);
          if (cut.frames.length) { st.got += cut.frames.length; show(new Blob([cut.frames[cut.frames.length - 1]], { type: 'image/jpeg' })); }
          return more();
        });
      }
      return more();
    }).then(null, function (e) {
      if (st.stop) return;
      // 一帧都没收到就失败了：多半是浏览器不支持这样读，换回 <img> 放 MJPEG；收到过：连接断了（程序重启），过一会儿重连
      if (!st.got && e && e.message === 'no-stream') WEB.mjpeg = true;
      setTimeout(function () { if (WEB.stream === st && WEB.sid === sid && WEB.open && webHere()) webAttach(sid); }, st.got ? 1500 : 3000);
    });
  }

  function webAttach(sid) {
    var img = $('wp-img');
    if (!img) return;
    webDetach();
    if (!WEB.mjpeg && canStreamFrames()) { img.onerror = null; webStream(sid); return; }
    img.onerror = function () {
      // 程序重启、连接断了：过一会儿重连（面板还开着、还是这个对话才连）
      setTimeout(function () { if (WEB.sid === sid && WEB.open && webHere()) img.src = webStreamUrl(sid); }, 3000);
    };
    img.src = webStreamUrl(sid);
  }

  function webDetach() {
    var st = WEB.stream;
    WEB.stream = null;
    if (!st) return;
    st.stop = true;
    try { if (st.ctl) st.ctl.abort(); } catch (e) { /* 忽略 */ }
    if (st.url) { var u = st.url; setTimeout(function () { URL.revokeObjectURL(u); }, 1000); }
  }

  function webConnect(sid) {
    webDisconnect();
    WEB.sid = sid;
    // 先确定排版，再请求首帧。否则用户看到的可能是上次关闭时不同宽高的页面。
    WEB.attaching = true;
    WEB.sizeSent = '';
    webSize();
    webFetchState(sid);
    renderWeb();
  }

  /** 告诉服务端面板画面区域有多大：网页按这个比例排版，画面正好铺满（宽至少 1024，再窄就缩小显示）。 */
  function webSize() {
    var stage = $('wp-stage');
    var sid = WEB.sid;
    if (!sid || !stage || WEB.sizing) return;
    var key = sid + ':' + Math.round(stage.clientWidth / 8) + 'x' + Math.round(stage.clientHeight / 8);
    if (key !== WEB.sizeSent && stage.clientWidth >= 100 && stage.clientHeight >= 100) {
      if (WEB.pointer) WEB.pointer.cancel();
      var req = WEB.sizing = api('POST', '/api/browser/size', { session_id: sid, width: stage.clientWidth, height: stage.clientHeight });
      req.then(function () {
        if (WEB.sizing !== req) return;   // 中途关了面板或切换了任务
        WEB.sizing = null;
        WEB.sizeSent = key;
        webSize();                       // 请求期间又改过大小，只补发最新的一次
      }, function (err) {
        if (WEB.sizing !== req) return;
        if (err && err.status >= 400 && err.status < 500) {
          WEB.sizing = null;
          toast(err.message || '暂时无法调整网页，重新打开面板后再试。', 'warn');
          return;
        }
        setTimeout(function () {
          if (WEB.sizing === req) { WEB.sizing = null; webSize(); }
        }, 1500);
      });
      return;
    }
    if (WEB.attaching) { WEB.attaching = false; webAttach(sid); }
  }

  function webDisconnect() {
    var sid = WEB.sid;
    WEB.attaching = false;
    WEB.sizing = null;
    if (WEB.pointer) WEB.pointer.cancel();
    // 已经松手的操作仍交给原标签页。中途关掉面板的，只释放已经发出的按下。
    var starts = new Set(), ends = new Set();
    WEB.q.forEach(function (it) {
      if (it.sid !== sid) return;
      if (it.p.kind === 'dragstart') starts.add(it.p.drag_id);
      if (it.p.kind === 'dragend') ends.add(it.p.drag_id);
    });
    WEB.q = WEB.q.filter(function (it) {
      if (it.sid !== sid || ends.has(it.p.drag_id)) return true;
      if (it.p.kind !== 'move' && !it.p.kind.startsWith('drag')) return true;
      if (it.p.kind === 'dragcancel' && !starts.has(it.p.drag_id)) return true;
      it.finish();
      return false;
    });
    WEB.busyNav = null;
    webDetach();
    var img = $('wp-img');
    if (img) { img.hidden = true; img.onerror = null; img.src = BLANK_GIF; }     // 换掉 src，浏览器就会断开画面的连接
    WEB.sid = null;
  }

  function webFetchState(sid) {
    var requestedAt = WEB.state;
    return api('GET', '/api/browser/state?session_id=' + encodeURIComponent(sid)).then(function (d) {
      d = d || {};
      // 事件流已给出更新的网页或弹框时，不能用较早开始的查询覆盖它。
      if (WEB.sid === sid && WEB.state !== requestedAt) return WEB.state;
      WEB.avail[sid] = d.available !== false;
      if (WEB.sid === sid) webSetState(d);
      if (S.sid === sid) renderWebToggle();
      return d;
    }, function () { return null; });
  }

  function webSetState(next) {
    var old = WEB.state;
    if (WEB.pointer && old && old.open && (!next.open || (old.url && next.url && old.url !== next.url))) {
      WEB.pointer.cancel();
    }
    WEB.state = next;
    renderWeb();
  }

  /** 打开了另一个对话：那个对话有开着的网页就接着显示；没有就收起面板（你手动打开的除外）。 */
  function webOnTask(sid) {
    WEB.state = null;
    webFetchState(sid).then(function (d) {
      if (S.sid !== sid || !WEB.open) return;
      if (!d || !d.open) { WEB.open = false; applyWeb(); }
    });
    if (WEB.open) applyWeb();
  }

  function onBrowserView(sid, p) {
    if (!sid) return;
    if (p.dialog && WEB.handoffDialogChecks) WEB.handoffDialogChecks.forEach(function (check) { check(sid); });
    WEB.avail[sid] = true;
    if (sid === WEB.sid) {
      var next = Object.assign({}, WEB.state || {}, p);
      if (!p.frozen) delete next.frozen;        // "卡住了"只在后端这一次明说时才算，不沿用上一次的
      webSetState(next);
    }
    if (sid === S.sid) {
      if (p.open && !WEB.open && !WEB.closedFor[sid] && isWide()) setWebOpen(true, false);
      else renderWebToggle();
      if (p.note) toast(p.note, 'info');
    }
  }

  function webOnEvent(ev) {
    var p = ev.payload || {};
    var tool = str(p.tool);
    var sid = S.sid;
    if (ev.type === 'tool_started' && /^browser_/.test(tool)) {
      WEB.acting[sid] = true;
      if (S.browserView === 'own') {
        // 版本 30：在你自己的 Chrome 里操作，网页就在你的 Chrome 里，右边不开面板；提示一次在哪看
        if (!WEB.ownHinted) { WEB.ownHinted = true; toast('在你的 Chrome 里操作：看「助手」那一组标签页。', 'info'); }
        return;
      }
      WEB.avail[sid] = true;
      if (!WEB.open && !WEB.closedFor[sid] && isWide()) setWebOpen(true, false);
      else renderWebToggle();
      renderWeb();
    } else if ((ev.type === 'tool_result' || ev.type === 'approval_requested') && /^browser_/.test(tool)) {
      WEB.acting[sid] = false;
      renderWeb();
      if (WEB.sid === sid) webFetchState(sid);
    } else if (ev.type === 'status') {
      var st = p.status;
      if (st !== 'running') { WEB.acting[sid] = false; renderWeb(); }
      // Agent 停下来等你回答（例如请你登录、过人机验证）：网页开着就把面板打开
      if (st === 'waiting_input' && WEB.state && WEB.state.open && !WEB.open && !WEB.closedFor[sid] && isWide()) setWebOpen(true, false);
    }
  }

  function renderWeb() {
    var st = WEB.state;
    var screen = $('wp-screen'), empty = $('wp-empty'), foot = $('wp-foot'), addr = $('wp-addr');
    if (!screen) return;
    var open = !!(st && st.open);
    screen.hidden = !open;
    empty.hidden = open;
    if (!open) {
      clear(empty);
      var fail = WEB.fail && WEB.fail[WEB.sid];
      if (st && st.available === false) {
        empty.appendChild(h('p', { class: 'wp-empty-title', text: '「操作网页」现在用不了' }));
        if (st.reason) empty.appendChild(h('p', { text: st.reason }));
      } else if (fail) {
        empty.appendChild(h('p', { class: 'wp-empty-title', text: '网页没打开' }));
        empty.appendChild(h('p', { class: 'wp-empty-err', text: fail.text }));
        empty.appendChild(h('p', null, h('button', { class: 'btn btn-sm btn-primary', type: 'button', text: WEB.busyNav ? '正在重试…' : '重试',
          disabled: !!WEB.busyNav, on: { click: function () { renderWeb(); return webNav(fail.action, fail.url); } } })));
      } else {
        empty.appendChild(h('p', { class: 'wp-empty-title', text: '这个对话还没有打开网页' }));
        empty.appendChild(h('p', { text: 'Agent 打开网页后会显示在这里，你可以看着它操作，也可以直接在画面上点、滚动、打字。' }));
        empty.appendChild(h('p', { text: '也可以在上面输入网址或要搜的词，自己先打开，比如先登录要用的系统。' }));
      }
    }
    if (addr && document.activeElement !== addr) addr.value = open ? str(st.url) : '';
    var acting = !!WEB.acting[WEB.sid];
    var frozen = open && !!st.frozen;
    foot.classList.toggle('is-agent', acting && open && !frozen);
    foot.classList.toggle('is-frozen', frozen);
    // 网页卡住了（它自己的脚本不动了）：画面停在最后一帧，点、滚都没用。告诉用户点刷新——后端会换一个新的标签页重新打开
    foot.textContent = frozen ? '网页卡住了，没有响应。点上面的刷新重新打开它。'
      : acting && open ? 'Agent 正在操作这个网页'
      : !open ? '' : st.view === 'window' ? '浏览器开在单独的窗口里，这里同步显示。' : (str(st.title) || '点画面就能操作；要打字，先点一下输入框。');
    renderWebDialog(open ? st.dialog : null);
    if (webHere() && S.view && S.view.sid === WEB.sid) renderHandoffBar(S.view);
  }

  function renderWebDialog(d) {
    var box = $('wp-dialog');
    if (!box) return;
    var sid = WEB.sid;
    var identity = d && d.dialog_id ? sid + '/' + d.dialog_id : '';
    if (identity && identity === WEB.dialogIdentity) return;     // 保留焦点和员工正在填写的内容
    WEB.dialogIdentity = identity;
    clear(box);
    box.hidden = !d;
    if (!d) return;
    var kinds = { alert: '网页提示', confirm: '网页要你确认', prompt: '网页要你填写' };
    box.setAttribute('aria-label', kinds[d.type] || '网页弹框');
    box.appendChild(h('p', { class: 'wp-dialog-kind', text: kinds[d.type] || '网页弹框' }));
    box.appendChild(h('p', { class: 'wp-dialog-msg', text: str(d.message) }));
    var inp = d.type === 'prompt' ? h('input', { type: 'text', value: str(d['default']), 'aria-label': '要填的内容' }) : null;
    if (inp) box.appendChild(inp);
    var sending = false;
    function answer(accept) {
      if (WEB.sid !== sid || identity !== WEB.dialogIdentity || sending) return;
      sending = true;
      var reply = api('POST', '/api/browser/dialog', { session_id: sid, dialog_id: d.dialog_id, accept: accept, text: inp ? inp.value : null })
        .then(function (r) { if (!r || !r.ok) throw new Error('网页未收到这次弹框答复，请核对后重试。'); });
      return trackWebRequest(sid, reply.finally(function () {
        if (WEB.sid === sid && identity === WEB.dialogIdentity) return webFetchState(sid);
      }).finally(function () {
        sending = false;
      }));
    }
    var acts = h('div', { class: 'wp-dialog-acts' });
    if (d.type !== 'alert') acts.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '取消', on: { click: function () { return answer(false); } } }));
    var ok = h('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '确定', on: { click: function () { return answer(true); } } });
    acts.appendChild(ok);
    box.appendChild(acts);
    setTimeout(function () { (inp || ok).focus(); }, 0);
  }

  /** 发一个操作：按顺序一个一个发（点了再打字，顺序不能乱）；出错只提示一次。 */
  /**
   * 把面板里的一下操作排进队里（docs/操控电脑.md 9.7）。一次只有一个请求在路上，按顺序发；
   * 还没发出去的：鼠标移动只留最新的一个，连着的滚动合成一个（滚得再快也不会越积越多）。
   * 返回一个 Promise：这一下（或者合进去的那一下）发完时完成。
   */
  function webQueue(q, sid, p) {
    var last = q.length ? q[q.length - 1] : null;
    if (last && last.sid === sid && last.p.kind === p.kind &&
        (p.kind === 'move' || p.kind === 'wheel' || (p.kind === 'dragmove' && last.p.drag_id === p.drag_id))) {
      if (p.kind === 'wheel') {
        var cl = function (v) { return Math.max(-5000, Math.min(5000, v)); };
        last.p = { kind: 'wheel', x: p.x, y: p.y, dx: cl((last.p.dx || 0) + (p.dx || 0)), dy: cl((last.p.dy || 0) + (p.dy || 0)) };
      } else last.p = p;
      return last;
    }
    var it = { sid: sid, p: p };
    it.done = new Promise(function (resolve) { it.finish = resolve; });
    q.push(it);
    return it;
  }

  function webSend(payload) {
    var sid = WEB.sid;
    if (!sid || WEB.busyNav) return Promise.resolve();
    var it = webQueue(WEB.q, sid, payload);
    webPump();
    return it.done;
  }

  function webInputSettled(web, sid) {
    var pending = web.q.filter(function (it) { return it.sid === sid; });
    if (web.inflight && web.inflight.sid === sid) pending.push(web.inflight);
    if (web.employeeRequests) pending = pending.concat(web.employeeRequests.filter(function (it) { return it.sid === sid; }));
    return Promise.all(pending.map(function (it) { return it.done; }));
  }

  function trackWebRequest(sid, request) {
    var pending = WEB.employeeRequests || (WEB.employeeRequests = []);
    var it = { sid: sid, done: request.then(function (r) { return r !== false; }, function () { return false; }) };
    pending.push(it);
    it.done.then(function () { pending.splice(pending.indexOf(it), 1); });
    return request;
  }

  function webPump() {
    if (WEB.inflight || !WEB.q.length) return;
    var it = WEB.q.shift();
    WEB.inflight = it;
    api('POST', '/api/browser/input', Object.assign({ session_id: it.sid }, it.p)).then(function () { return true; }, function (e) {
      if (it.sid === WEB.sid && Date.now() - WEB.errAt > 4000) { WEB.errAt = Date.now(); toast((e && e.message) || '网页没响应', 'warn'); }
      return false;
    }).then(function (ok) {
      WEB.inflight = null;
      it.finish(ok);
      webPump();
    });
  }

  /** 点下去的地方先闪一下：画面要等网页那边画好才变，这一下让你马上知道点到了。 */
  function webRipple(e) {
    var screen = $('wp-screen');
    if (!screen || !e) return;
    var r = screen.getBoundingClientRect();
    var dot = h('span', { class: 'wp-ripple', 'aria-hidden': 'true' });
    dot.style.left = (e.clientX - r.left) + 'px';
    dot.style.top = (e.clientY - r.top) + 'px';
    screen.appendChild(dot);
    setTimeout(function () { if (dot.parentNode) dot.parentNode.removeChild(dot); }, 500);
  }

  /** 给人看的出错说明：后端现在只给一句话；万一是很长的原始输出（老后端），只留第一句，免得糊满面板。 */
  function webErrText(e) {
    var m = str(e && e.message).trim() || '没打开';
    var first = m.split(/\n| - \[pid=| --[a-z]/)[0].trim();
    return clip(m.length > 200 ? (first || m) : m, 200);
  }

  function webNav(action, url) {
    var sid = WEB.sid;
    if (!sid) return Promise.resolve();
    if (WEB.pointer) WEB.pointer.cancel();
    var ready = webInputSettled(WEB, sid);
    WEB.acting[sid] = false;
    WEB.fail = WEB.fail || {};
    var nav = WEB.busyNav = {};
    var request = ready.then(function () {
      if (WEB.busyNav === nav) return api('POST', '/api/browser/nav', { session_id: sid, action: action, url: url || '' });
      return false;
    });
    return trackWebRequest(sid, request).then(function () {
      if (WEB.busyNav !== nav) return;
      WEB.busyNav = false;
      delete WEB.fail[sid];
      return webFetchState(sid);
    }, function (e) {
      if (WEB.busyNav !== nav) return;
      WEB.busyNav = false;
      var open = !!(WEB.state && WEB.state.open);
      // 网页还没开起来（多半是浏览器没启动）：原因写在面板里，带一个重试；已经开着的页面上出的错只弹一下
      if (!open) { WEB.fail[sid] = { text: webErrText(e), action: action, url: url || '' }; renderWeb(); }
      else toast(webErrText(e), 'warn');
    });
  }

  function webPos(e) {
    var img = $('wp-img');
    if (WEB.sizing || !img || img.hidden || !(img.naturalWidth > 1)) return null;
    var r = img.getBoundingClientRect();
    if (!r.width || !r.height) return null;
    var cl = function (v) { return Math.max(0, Math.min(1, v)); };
    var vw = (WEB.state && WEB.state.w) || 1280;
    return { x: cl((e.clientX - r.left) / r.width), y: cl((e.clientY - r.top) / r.height), scale: vw / r.width };
  }

  function bindWebPointer(img, position, send, focus) {
    var press = null, suppressClick = false;

    function packet(kind, p) {
      var payload = { kind: kind, drag_id: press.id };
      if (p) { payload.x = p.x; payload.y = p.y; }
      send(payload);
    }

    function release() {
      var id = press.pointer;
      press = null;
      if (img.hasPointerCapture(id)) img.releasePointerCapture(id);
    }

    function cancel() {
      if (!press) return;
      suppressClick = true;
      if (press.id) packet('dragcancel');
      release();
    }

    function beginDrag(e) {
      if (!press.id && Math.hypot(e.clientX - press.x, e.clientY - press.y) >= 4) {
        press.id = typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID()
          : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
        packet('dragstart', press.origin);
      }
      return !!press.id;
    }

    img.addEventListener('pointerdown', function (e) {
      if (!e.isPrimary || e.button !== 0 || press) return;
      suppressClick = false;
      var origin = position(e);
      if (!origin) return;
      press = { pointer: e.pointerId, x: e.clientX, y: e.clientY, origin: origin, id: null };
      img.setPointerCapture(e.pointerId);
    });
    img.addEventListener('pointermove', function (e) {
      if (!press || press.pointer !== e.pointerId) return;
      if (!(e.buttons & 1)) { cancel(); return; }
      var p = position(e);
      if (p && beginDrag(e)) { e.preventDefault(); packet('dragmove', p); }
    });
    img.addEventListener('pointerup', function (e) {
      if (!press || press.pointer !== e.pointerId) return;
      var p = position(e);
      if (!p) { cancel(); return; }
      if (beginDrag(e)) {
        suppressClick = true;
        packet('dragend', p);
        focus();
      }
      release();
    });
    function lost(e) { if (press && press.pointer === e.pointerId) cancel(); }
    img.addEventListener('pointercancel', lost);
    img.addEventListener('lostpointercapture', lost);
    return {
      cancel: cancel,
      takeClick: function () { var allowed = !suppressClick; suppressClick = false; return allowed; }
    };
  }

  var WEB_KEYS = { Enter: 1, Backspace: 1, Delete: 1, Tab: 1, Escape: 1, ArrowUp: 1, ArrowDown: 1, ArrowLeft: 1, ArrowRight: 1,
                   Home: 1, End: 1, PageUp: 1, PageDown: 1 };

  /** 按键 → 发给网页的键名；不发的返回 ''；交给输入框自己处理（打字、粘贴、输入法）的返回 null。 */
  function webKeyName(e) {
    if (e.isComposing || e.keyCode === 229) return null;
    if (e.metaKey || e.ctrlKey) {
      var k = String(e.key || '').toLowerCase();
      if (k === 'a') return 'ControlOrMeta+a';
      if (k === 'z') return e.shiftKey ? 'ControlOrMeta+Shift+z' : 'ControlOrMeta+z';
      if (k === 'v') return null;
      return '';
    }
    if (WEB_KEYS[e.key]) {
      if (e.shiftKey && (e.key === 'Tab' || e.key === 'Enter')) return 'Shift+' + e.key;
      return e.key;
    }
    return null;
  }

  function webFlushKeys() {
    var keys = $('wp-keys');
    var v = keys.value;
    if (!v) return;
    keys.value = '';
    for (var i = 0; i < v.length; i += 2000) webSend({ kind: 'text', text: v.slice(i, i + 2000) });
  }

  function bindWeb() {
    var screen = $('wp-screen'), img = $('wp-img'), keys = $('wp-keys');
    if (!screen) return;
    img.addEventListener('load', function () {
      // 隐藏用于断开旧连接的 1×1 占位图，直到本次真正的画面已加载。
      if (WEB.sid && img.src !== BLANK_GIF && img.naturalWidth > 1) img.hidden = false;
    });
    [['wp-back', 'back', '后退'], ['wp-fwd', 'chevron', '前进'], ['wp-reload', 'reload', '刷新'], ['wp-close', 'x', '关闭']].forEach(function (b) {
      var el = $(b[0]);
      if (el && !el.firstChild) el.appendChild(icon(b[1], 16));
    });
    on('btn-web-toggle', 'click', function () { setWebOpen(!(WEB.open && webHere()), true); });
    on('wp-close', 'click', function () { setWebOpen(false, true); });
    on('wp-back', 'click', function () { return webNav('back'); });
    on('wp-fwd', 'click', function () { return webNav('forward'); });
    on('wp-reload', 'click', function () { return webNav('reload'); });
    on('wp-addr-form', 'submit', function (e) {
      e.preventDefault();
      var inp = $('wp-addr');
      var v = String(inp.value || '').trim();
      if (!v || !S.sid) return;
      if (WEB.sid !== S.sid) { WEB.open = true; applyWeb(); }
      inp.blur();
      return webNav('go', v);
    });
    on('wp-addr', 'keydown', function (e) {
      if (e.key === 'Escape') { e.preventDefault(); e.target.value = WEB.state && WEB.state.open ? str(WEB.state.url) : ''; e.target.blur(); }
    });
    WEB.pointer = bindWebPointer(img, function (e) {
      return WEB.sid && !WEB.busyNav ? webPos(e) : null;
    }, webSend, function () { keys.focus({ preventScroll: true }); });
    window.addEventListener('blur', WEB.pointer.cancel);
    document.addEventListener('visibilitychange', function () { if (document.hidden) WEB.pointer.cancel(); });
    img.addEventListener('click', function (e) {
      e.preventDefault();
      if (!WEB.pointer.takeClick()) return;
      var p = webPos(e);
      if (!p) return;
      if (e.detail === 1) { webRipple(e); webSend({ kind: 'click', x: p.x, y: p.y }); }
      else if (e.detail === 2) webSend({ kind: 'dblclick', x: p.x, y: p.y });
      keys.focus({ preventScroll: true });
    });
    img.addEventListener('mousemove', function (e) {
      if (e.buttons) return;
      if (Date.now() - WEB.moveAt < 100) return;       // 只为了让悬停菜单出得来，不用每一下都发（排队时只留最新的）
      WEB.moveAt = Date.now();
      var p = webPos(e);
      if (p) webSend({ kind: 'move', x: p.x, y: p.y });
    });
    screen.addEventListener('wheel', function (e) {
      var p = webPos(e);
      if (!p) return;
      e.preventDefault();
      var k = e.deltaMode === 1 ? 32 : e.deltaMode === 2 ? 600 : 1;
      // 马上发；前一个还在路上时，后面的滚动在队里合成一个
      var dx = Math.max(-5000, Math.min(5000, e.deltaX * k * p.scale)), dy = Math.max(-5000, Math.min(5000, e.deltaY * k * p.scale));
      if (dx || dy) webSend({ kind: 'wheel', x: p.x, y: p.y, dx: dx, dy: dy });
    }, { passive: false });
    keys.addEventListener('focus', function () { screen.classList.add('is-focus'); });
    keys.addEventListener('blur', function () { webFlushKeys(); screen.classList.remove('is-focus'); });
    keys.addEventListener('keydown', function (e) {
      var name = webKeyName(e);
      if (name === null) return;
      e.preventDefault();
      if (!name) return;
      webFlushKeys();
      webSend({ kind: 'key', key: name });
    });
    keys.addEventListener('input', function (e) { if (!e.isComposing) webFlushKeys(); });
    keys.addEventListener('compositionend', function () { setTimeout(webFlushKeys, 0); });
    if (typeof ResizeObserver !== 'undefined') {
      var sizeTimer = null;
      new ResizeObserver(function () {
        clearTimeout(sizeTimer);
        sizeTimer = setTimeout(webSize, 250);
      }).observe($('wp-stage'));
    }
  }

  /* ---------------- 右栏开关 ----------------
   * 宽屏：右栏默认收起，点顶部"计划与成品"打开（记住这个选择）；窄屏：右栏是抽屉。
   */

  function isWide() { return (window.innerWidth || 1400) > 1100; }

  function rightShown() {
    if (S.route !== 'task') return false;
    return isWide() ? !!S.rightOpen : document.body.classList.contains('show-right');
  }

  function applyRight() {
    document.body.classList.toggle('right-closed', !S.rightOpen);
    var rt = $('btn-right-toggle');
    if (rt) rt.setAttribute('aria-expanded', rightShown() ? 'true' : 'false');
  }

  function setRightOpen(open) {
    S.rightOpen = !!open;
    try { localStorage.setItem('ca.right', S.rightOpen ? '1' : '0'); } catch (e) { /* 忽略 */ }
    applyRight();
  }

  function toggleRight() {
    if (isWide()) {
      slideColumns();
      setRightOpen(!S.rightOpen);
      if (S.rightOpen) { S.rightSig = null; renderRight(); }
      else if (S.preview) closePreview();
    } else {
      toggleDrawer('right');
    }
    if (S.view) renderTask();
  }

  /* ---------------- 左栏 ---------------- */

  function renderWorkspace() {
    switchDraft('home', homeDraftKey());
    renderFolders();
    renderFolderTags();
  }

  var SVG_NS = 'http://www.w3.org/2000/svg';

  /** 线条图标：16×16、线宽 1.5、圆头，颜色跟随文字。每个图标是几段 path。 */
  var ICONS = {
    history: ['M2.25 6.5A5.8 5.8 0 1 1 3.2 11','M2 2.9v3.8h3.8M8 4.9v3.2l2 1.25'],
    stopTask: ['M4.25 3.25h7.5a1 1 0 0 1 1 1v7.5a1 1 0 0 1-1 1h-7.5a1 1 0 0 1-1-1v-7.5a1 1 0 0 1 1-1z'],
    playTask: ['M4 3.1a.6.6 0 0 1 .9-.5l8 4.9a.6.6 0 0 1 0 1l-8 4.9a.6.6 0 0 1-.9-.5z'],
    branch: ['M4 2.5v6c0 2.5 2 3.5 4.5 3.5h5M4 7.75c0-2.1 1.75-3.5 4-3.5h5.5','M11 2l2.5 2.25L11 6.5m0 3.25L13.5 12 11 14.25'],
    editText: ['M3 10.75 11.5 2.25a.7.7 0 0 1 1 0l1.25 1.25a.7.7 0 0 1 0 1L5.25 13l-3 .75z','m9.75 4 2.25 2.25M8.5 13.5H14'],
    trash: ['M2.5 4h11M6 4V2.25h4V4M4 4l.5 9.5h7L12 4M6.75 6.75v4m2.5-4v4'],
    attach: ['m6.7 8.95 4.65-4.65a1.6 1.6 0 0 1 2.25 2.25l-6 6a3 3 0 0 1-4.25-4.25l6.3-6.25'],
    template: ['M2.5 2.75h11v10.5h-11zM2.5 6.25h11m-7.5 0v7'],
    contrast: ['M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2zM8 2v12M10 4v8M12 6v4'],
    cube: ['M8 1.6 14 5v6L8 14.4 2 11V5zM2 5l6 3.3L14 5M8 8.3v6M5 3.3l6 3.35'],
    library: ['M2.5 2.5v11m3-11v11m3-11v11M11 3l2.5 10.5'],
    scope: ['M2.25 5V2.25H5M11 2.25h2.75V5M13.75 11v2.75H11M5 13.75H2.25V11','M8 5a3 3 0 1 0 0 6 3 3 0 0 0 0-6z'],
    help: ['M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2z','M6.2 6.25a1.85 1.85 0 1 1 2.55 1.7C8.2 8.2 8 8.6 8 9.2m0 2v.1'],
    trace: ['M2 3.75h7m-4 4.25h9M2 12.25h5', 'M11 3.75h3M9.5 12.25H12'],
    newChat: ['M3 10.75A5.8 5.8 0 1 1 5.15 13L2 14z','M8 5.5v5m-2.5-2.5h5'],
    folderOpen: ['M2 11.5v-8h4.5l1.25 1.6H13v1.2', 'M2 12.8l1.9-5h10.3l-1.9 5H2z'],
    folderNew: ['M8.75 4.5h-1.3L6 3H2v10h11V8.75', 'M12.5 2.3v4.4M10.3 4.5h4.4'],
    shield: ['M8 1.8C6.5 3 4.8 3.5 2.8 3.9v3.6c0 3.2 2.7 5.6 5.2 6.7 2.5-1.1 5.2-3.5 5.2-6.7V3.9Q10 3.5 8 1.8Z','m5.8 7.8 1.6 1.6 3-3'],
    expand: ['m4.25 6.4 3.75 3.5 3.75-3.5'],
    mic: ['M6 4a2 2 0 0 1 4 0v3a2 2 0 0 1-4 0z', 'M3.5 7a4.5 4.5 0 0 0 9 0M8 11.5v2.75'],
    plus: ['M8 3.25v9.5M3.25 8h9.5'],
    search: ['M7 2.75a4.25 4.25 0 1 0 0 8.5 4.25 4.25 0 0 0 0-8.5z', 'M10.1 10.1l3.15 3.15'],
    sidebar: ['M2.75 3.25h10.5v9.5H2.75z', 'M6.25 3.25v9.5'],
    menu: ['M2.75 4.5h10.5M2.75 8h10.5M2.75 11.5h10.5'],
    book: ['M3.25 2.75h7.5l2 2v8.5h-9.5z', 'M5.75 6.25h4.5M5.75 8.75h4.5M5.75 11.25h2.5'],
    lock: ['M4.25 7.25h7.5v6h-7.5z', 'M5.75 7.25V5.5a2.25 2.25 0 0 1 4.5 0v1.75'],
    tools: ['M2.75 4.25h10.5M2.75 8h10.5M2.75 11.75h6.5'],
    memory: ['M4.25 2.75h7.5v10.5L8 10.75l-3.75 2.5z'],
    clock: ['M8 2.25a5.75 5.75 0 1 0 0 11.5 5.75 5.75 0 0 0 0-11.5z', 'M8 4.75V8l2.25 1.5'],
    skill: ['M9 1.75 3.75 9h4.25l-1 5.25L12.25 7H8z'],
    settings: ['M2.75 4.5h6.5M11.75 4.5h1.5M2.75 11.5h1.5M6.75 11.5h6.5', 'M10.5 3a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3zM5.5 10a1.5 1.5 0 1 0 0 3 1.5 1.5 0 0 0 0-3z'],
    command: ['M5.5 5.5h5v5h-5z', 'M5.5 5.5V4.25a1.5 1.5 0 1 0-1.5 1.25zM10.5 5.5V4.25a1.5 1.5 0 1 1 1.5 1.25zM5.5 10.5v1.25a1.5 1.5 0 1 1-1.5-1.25zM10.5 10.5v1.25a1.5 1.5 0 1 0 1.5-1.25z'],
    chat: ['M2.75 3.75h10.5v7h-6l-3 2.5v-2.5h-1.5z'],
    more: ['M3.5 8h.01M8 8h.01M12.5 8h.01'],
    chevron: ['M6.25 4l4 4-4 4'],
    down: ['M4 6.25l4 4 4-4'],
    check: ['M3.5 8.25l3 3 6-6.5'],
    x: ['M4.25 4.25l7.5 7.5M11.75 4.25l-7.5 7.5'],
    copy: ['M5.75 5.75h7.5v7.5h-7.5z', 'M3.25 10.25v-7h7'],
    download: ['M8 2.75v7.5M4.75 7.25 8 10.5l3.25-3.25M3 13.25h10'],
    file: ['M4 1.75h5.25L12.5 5v9.25h-8.5z', 'M9 1.75V5.25h3.5'],
    folder: ['M2 4.25c0-.69.56-1.25 1.25-1.25h3l1.5 1.75h5c.69 0 1.25.56 1.25 1.25v5.75c0 .69-.56 1.25-1.25 1.25h-9.5C2.56 13 2 12.44 2 11.75z'],
    alert: ['M8 2.25a5.75 5.75 0 1 0 0 11.5 5.75 5.75 0 0 0 0-11.5z', 'M8 5v3.5M8 10.75h.01'],
    info: ['M8 2.25a5.75 5.75 0 1 0 0 11.5 5.75 5.75 0 0 0 0-11.5z', 'M8 7.25v3.5M8 5.25h.01'],
    spark: ['M8 2.5v3M8 10.5v3M2.5 8h3M10.5 8h3M4.4 4.4l1.6 1.6M10 10l1.6 1.6M4.4 11.6 6 10M10 6l1.6-1.6'],
    undo: ['M5.5 4.25 2.75 7l2.75 2.75', 'M2.75 7h6.5a3.5 3.5 0 0 1 0 7H7.5'],
    summary: ['M3 3.75h10M3 6.75h10M3 9.75h6.5M3 12.75h4'],
    globe: ['M8 2.25a5.75 5.75 0 1 0 0 11.5 5.75 5.75 0 0 0 0-11.5z', 'M2.25 8h11.5', 'M8 2.25c1.6 1.6 2.4 3.5 2.4 5.75S9.6 12.15 8 13.75C6.4 12.15 5.6 10.25 5.6 8S6.4 3.85 8 2.25z'],
    monitor: ['M2.25 3h11.5v7.5H2.25z', 'M6 13.25h4M8 10.5v2.75'],
    back: ['M9.75 4l-4 4 4 4'],
    reload: ['M12.75 8a4.75 4.75 0 1 1-1.4-3.36', 'M12.75 2.75v2.75H10'],
    thumbUp: ['M5 7.25v6.5H2.75v-6.5z', 'M5 7.25 7.6 2.75c.85 0 1.4.6 1.4 1.4v2.1h3.05c.8 0 1.4.75 1.2 1.5l-1.05 4.6c-.15.6-.65 1-1.25 1H5'],
    thumbDown: ['M5 8.75v-6.5H2.75v6.5z', 'M5 8.75l2.6 4.5c.85 0 1.4-.6 1.4-1.4v-2.1h3.05c.8 0 1.4-.75 1.2-1.5l-1.05-4.6c-.15-.6-.65-1-1.25-1H5']
  };

  /** 建一个图标。name 是 ICONS 里的名字，也可以直接给一段 path。 */
  function icon(name, size) {
    var svg = document.createElementNS(SVG_NS, 'svg');
    var n = String(size || 16);
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('width', n);
    svg.setAttribute('height', n);
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    svg.setAttribute('class', 'ic');
    (ICONS[name] || [name]).forEach(function (d) {
      var p = document.createElementNS(SVG_NS, 'path');
      p.setAttribute('d', d);
      p.setAttribute('fill', 'none');
      p.setAttribute('stroke', 'currentColor');
      p.setAttribute('stroke-width', '1.5');
      p.setAttribute('stroke-linecap', 'round');
      p.setAttribute('stroke-linejoin', 'round');
      svg.appendChild(p);
    });
    return svg;
  }
  var IC_FILE = 'file';
  var IC_FOLDER = 'folder';

  /** index.html 里写了 data-icon 的元素：在最前面放上对应的图标（只放一次）。 */
  function paintIcons(root) {
    var els = (root || document).querySelectorAll('[data-icon]');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.querySelector(':scope > svg.ic')) continue;
      el.insertBefore(icon(el.getAttribute('data-icon'), 16), el.firstChild);
    }
  }

  /** 在默认空间之外的某个文件夹里吗。 */
  function inFolder() {
    var w = ws();
    return !!w && (S.defaultWs == null || w.id !== S.defaultWs);
  }

  /** 工作区树只加载当前模式下选中项目的对话，切换工作区时复用同一个列表和键盘事件。 */
  function renderFolders() {
    var box = $('folder-list'), tasks = $('task-list'), add = $('folder-connect');
    if (add) {
      add.disabled = !!S.picking;
      add.setAttribute('aria-busy', S.picking ? 'true' : 'false');
      add.title = S.picking ? '正在等你选择文件夹…' : '添加已有文件夹';
    }
    if (!box || !tasks) return;
    var previous = box.dataset.active, scroll = box.scrollTop;
    var folders = folderList(S.workspaces, S.defaultWs, S.wsId);
    var def = S.workspaces.find(function (w) { return w.id === S.defaultWs; });
    if (def) folders.unshift({ id: def.id, name: def.name === '默认' ? '默认工作区' : def.name || '默认工作区', path: def.path, current: def.id === S.wsId });
    clear(box);
    folders.forEach(function (f) {
      var current = f.current;
      var row = h('div', { class: 'folder-item' + (current ? ' is-current' : '') },
        h('button', { class: 'folder-open', type: 'button', 'aria-current': current ? 'true' : null,
          title: f.path, on: { click: function () {
            if (current) { tasks.hidden = !tasks.hidden; this.setAttribute('aria-expanded', String(!tasks.hidden)); slideNav(); }
            else setWorkspace(f.id);
          } }, 'aria-expanded': current && !tasks.hidden ? 'true' : 'false' },
          icon(current ? 'folderOpen' : IC_FOLDER), h('span', { class: 'folder-name', text: f.name })),
        h('button', { class: 'folder-more', type: 'button', 'aria-haspopup': 'menu', 'aria-expanded': 'false',
          'aria-label': '「' + f.name + '」的更多操作', title: '文件夹操作',
          on: { click: function (e) { openFolderMenu(e.currentTarget, f.id); } } }, '⋯'));
      box.appendChild(row);
      if (current) {
        if (previous !== f.id) { tasks.hidden = false; row.firstChild.setAttribute('aria-expanded', 'true'); }
        box.appendChild(tasks);
      }
    });
    if (!box.contains(tasks)) box.appendChild(tasks);
    box.dataset.active = S.wsId || '';
    var active = box.querySelector('.is-current.folder-item');
    box.scrollTop = scroll;
    if (active && previous !== S.wsId && (active.offsetTop < scroll || active.offsetTop + 76 > scroll + box.clientHeight)) {
      box.scrollTop = Math.max(0, active.offsetTop - 36);
    }
  }

  function showWorkspaceSearch(open) {
    var input = $('task-search');
    $('search-toggle').setAttribute('aria-expanded', String(open));
    show($('workspace-search'), open);
    if (open) {
      var row = document.querySelector('.folder-item.is-current .folder-open');
      if (row) row.setAttribute('aria-expanded', 'true');
      $('task-list').hidden = false;
      input.focus();
      input.select();
    } else {
      resetSearch(true);
      renderTaskList();
      $('search-toggle').focus();
    }
  }

  /** 输入框上方的"在「某某」文件夹里"。在默认空间时什么都不显示。 */
  function renderFolderTags() {
    var w = ws(), on = inFolder();
    ['home', 'composer'].forEach(function (which) {
      var el = $(which + '-folder');
      if (!el) return;
      clear(el);
      el.hidden = !on;
      if (!on) return;
      el.title = str(w.path);
      append(el, [icon(IC_FOLDER, 13), h('span', { class: 'ft-text' }, '在「', h('span', { class: 'strong', text: w.name }), '」文件夹里')]);
      // 新对话页可以退回默认空间；已经开始的对话属于这个文件夹，不能换
      if (which === 'home' && S.defaultWs != null) {
        el.appendChild(h('button', { class: 'ft-x', type: 'button', 'aria-label': '不用这个文件夹', title: '不用这个文件夹',
          text: '×', on: { click: function () { setWorkspace(S.defaultWs); } } }));
      }
    });
  }

  /* ---------------- 弹出菜单（+、⋯、文件夹操作、批准方式） ---------------- */

  var MENUS = ['mode-menu', 'plus-menu', 'folder-menu', 'task-menu', 'scope-menu', 'doc-pop'];
  var pop = { btn: null };

  /** 打开一个弹出菜单。再点同一个按钮就关上。build(menu) 往里放菜单项。 */
  function openPop(id, btn, build) {
    var menu = $(id);
    if (!menu || !btn) return;
    var same = !menu.hidden && pop.btn === btn;
    closeMenus();
    if (same) return;
    clear(menu);
    build(menu);
    menu.hidden = false;
    pop.btn = btn;
    btn.setAttribute('aria-expanded', 'true');
    placeMenu(menu, btn);
    var first = menu.querySelector('.menu-item:not([disabled])');
    if (first) first.focus();
  }

  /** 菜单贴着按钮放：下面放得下放下面，否则放上面；不超出窗口。 */
  function placeMenu(menu, btn) {
    var r = btn.getBoundingClientRect();
    var mh = menu.offsetHeight || 200, mw = menu.offsetWidth || 260;
    var vh = window.innerHeight || 800, vw = window.innerWidth || 1200;
    var top = r.bottom + 4;
    if (top + mh > vh - 8) top = Math.max(8, r.top - mh - 4);
    var left = Math.min(Math.max(8, r.left), vw - mw - 8);
    menu.style.top = top + 'px';
    menu.style.left = Math.max(8, left) + 'px';
  }

  function menuItem(label, desc, run, danger) {
    return h('button', { class: 'menu-item' + (danger ? ' is-danger' : ''), type: 'button', role: 'menuitem',
      on: { click: function () { var from = pop.btn; closeMenus(true); var out = run(); backToComposer(from); return out; } } },
      h('span', { class: 'mi-label', text: label }), desc ? h('span', { class: 'mi-desc', text: desc }) : null);
  }

  /**
   * 在输入框自己的菜单里选完一项（批准方式、加文件……），光标回输入框：选完就是要接着打字（版本 40）。
   * 以前焦点留在那个按钮上，按钮一重画就落空，得再点一下输入框。按 Esc 不选就关，焦点照旧回按钮。
   */
  function backToComposer(btn) {
    if (btn && btn.closest && btn.closest('.composer')) setTimeout(function () { focusComposer('view'); }, 0);
  }

  /** 关上所有弹出菜单。focusBack 为真时焦点回到打开菜单的按钮。返回是否关了什么。 */
  function closeMenus(focusBack) {
    var any = false;
    MENUS.forEach(function (id) { var m = $(id); if (m && !m.hidden) { m.hidden = true; any = true; } });
    var b = pop.btn;
    pop.btn = null;
    if (b) {
      if (b.hasAttribute('aria-expanded')) b.setAttribute('aria-expanded', 'false');
      if (focusBack && any && document.contains(b)) { try { b.focus(); } catch (e) { /* 忽略 */ } }
    }
    return any;
  }

  function openFolderMenu(btn, id) {
    var w = S.workspaces.filter(function (x) { return x.id === id; })[0];
    if (!w) return;
    openPop('folder-menu', btn, function (m) {
      m.appendChild(h('div', { class: 'menu-caption mono', text: w.path }));
      m.appendChild(menuItem('在这里开新对话', '', function () { setWorkspace(w.id); }));
      m.appendChild(menuItem('新建子文件夹', '建好后作为独立工作区打开', function () { openFolderDialog(true, w.path); }));
      m.appendChild(menuItem('改名…', '', function () { return renameFolder(w); }));
      m.appendChild(menuItem('说明和网络设置…', '告诉 Agent 这个文件夹里是什么', function () { setWorkspace(w.id, '#/settings/folder'); }));
      if (!w.is_default) {
        m.appendChild(h('div', { class: 'menu-sep' }));
        m.appendChild(menuItem('不再使用这个文件夹', '只从列表里去掉，文件不会动', function () { return removeFolder(w); }, true));
      }
    });
  }

  function renameFolder(w) {
    var name = window.prompt('给「' + w.name + '」换个名字：', w.name || '');
    if (name == null) return;
    name = name.trim();
    if (!name || name === w.name) return;
    return api('PATCH', '/api/workspaces/' + encodeURIComponent(w.id), { name: name.slice(0, 60) }).then(function (nw) {
      for (var i = 0; i < S.workspaces.length; i++) {
        if (S.workspaces[i].id === w.id) S.workspaces[i] = nw && nw.id ? nw : Object.assign({}, S.workspaces[i], { name: name });
      }
      renderWorkspace();
      toast('已改名。', 'info');
    });
  }

  function removeFolder(w) {
    if (!window.confirm('不再使用「' + w.name + '」？只是从列表里去掉，文件夹里的文件不会动。')) return;
    return api('DELETE', '/api/workspaces/' + encodeURIComponent(w.id)).then(function () {
      S.workspaces = S.workspaces.filter(function (x) { return x.id !== w.id; });
      var wasCurrent = S.wsId === w.id;
      if (wasCurrent) { S.wsId = null; resetSearch(true); }
      return loadState().then(function () {
        if (wasCurrent) go(S.workspaces.length ? '#/new' : '#/add');
        toast('已从列表里去掉「' + w.name + '」。', 'info');
      });
    });
  }

  /* ---------------- 连接文件夹 ----------------
   * 先弹系统自带的"选择文件夹"窗口（/api/pick_folder）；这台机器弹不了、或者程序是旧版本时，
   * 退回手工填名称和路径的对话框。用户点了取消就什么都不做。
   */

  function connectFolder() {
    if (S.picking) { toast('选择文件夹的窗口已经开着了。没看到的话，它可能在浏览器后面。', 'info'); return; }
    if (S.noPicker) { openFolderDialog(); return; }
    S.picking = true;
    renderFolders();          // "添加文件夹…"变成"请在弹出的窗口里选择…"，不能再点
    // 这个请求最长会等 120 秒（等用户在系统窗口里选）
    var note = pickNote('请在弹出的窗口里选择文件夹…（没看到的话，它可能在浏览器后面）');
    function done() { S.picking = false; note(); renderFolders(); }
    return api('POST', '/api/pick_folder', {}).then(function (d) {
      done();
      if (!d || d.supported === false) { S.noPicker = true; openFolderDialog(); return; }
      if (!d.path) return;                          // 用户点了取消，或者等太久窗口关了
      return addFolder(str(d.name), str(d.path));
    }, function (e) {
      done();
      if (e && e.status === 409) { toast('选择文件夹的窗口已经开着了。没看到的话，它可能在浏览器后面。', 'info'); return; }
      if (e && (e.missing || e.status === 404)) { S.noPicker = true; openFolderDialog(); return; }
      throw e;
    });
  }

  /** 建好文件夹并切过去，停在新对话页。已经连过的同一个文件夹直接切过去，不重复添加。 */
  function addFolder(name, path) {
    var have = S.workspaces.filter(function (w) { return samePath(w.path, path); })[0];
    if (have) {
      setWorkspace(have.id, '#/new');
      toast(have.id === S.defaultWs ? '这是默认的文件夹，已经回到全部对话。' : '「' + have.name + '」已经连过了，已切换过去。', 'info');
      return Promise.resolve(have);
    }
    var n = str(name).trim() || fileName(str(path).replace(/[\\\/]+$/, '')) || '文件夹';
    return api('POST', '/api/workspaces', { name: n.slice(0, 60), path: path }).then(function (w) {
      w = w && w.workspace ? w.workspace : w;
      if (!w || !w.id) throw new Error('文件夹没有连上，请再试一次。');
      S.workspaces.push(w);
      renderWorkspace();
      setWorkspace(w.id, '#/new');
      return w;
    });
  }

  var dialog = { returnFocus: null, creating: false, saving: false, picking: false };

  function updateDestination() {
    var parent = $('folder-path').value.trim(), name = $('folder-name').value.trim();
    var sep = parent.indexOf('\\') >= 0 ? '\\' : '/';
    setText($('folder-destination'), dialog.creating && parent && name
      ? '将创建 ' + parent.replace(/[\\/]+$/, '') + sep + name
      : '可粘贴电脑上的完整路径。');
  }

  function openFolderDialog(creating, parent) {
    var d = $('folder-dialog');
    if (!d || dialog.saving || dialog.picking) return;
    closeMenus();
    if (d.hidden) dialog.returnFocus = document.activeElement;
    dialog.creating = !!creating;
    setText($('folder-dialog-title'), creating ? '新建文件夹' : '添加已有文件夹');
    setText($('folder-explain'), creating ? '在本机创建一个空文件夹，并将它作为工作区打开。' : '连接这个文件夹，原有文件保留在原处。');
    setText($('folder-submit'), creating ? '创建并打开' : '添加已有文件夹');
    setText($('folder-path-label'), creating ? '上级文件夹' : '文件夹路径');
    setText($('folder-name-label'), creating ? '文件夹名称' : '显示名称（可选）');
    $('folder-name').placeholder = creating ? '例如 招聘项目' : '默认使用文件夹名称';
    $('folder-name').required = !!creating;
    $('folder-name').value = '';
    $('folder-path').value = creating ? parent || (ws() || {}).path || '' : '';
    $('folder-browse').hidden = !!S.noPicker;
    $('folder-error').hidden = true;
    updateDestination();
    d.hidden = false;
    syncScrim();
    $(creating ? 'folder-name' : 'folder-path').focus();
  }

  function browseFolderParent() {
    if (dialog.picking || dialog.saving || S.picking) return;
    dialog.picking = true;
    $('folder-browse').disabled = $('folder-submit').disabled = true;
    $('folder-error').hidden = true;
    return api('POST', '/api/pick_folder', {}).then(function (d) {
      if (!d || !d.supported) {
        S.noPicker = true;
        $('folder-browse').hidden = true;
        $('folder-path').focus();
        setText($('folder-destination'), '系统选择窗口不可用，请粘贴完整路径。');
      } else if (d.path) {
        $('folder-path').value = d.path;
        updateDestination();
      }
    }, function (err) {
      setText($('folder-error'), err.message || '请选择其他位置或直接粘贴路径。');
      $('folder-error').hidden = false;
    }).finally(function () {
      dialog.picking = false;
      $('folder-browse').disabled = $('folder-submit').disabled = false;
    });
  }

  function closeFolderDialog() {
    var d = $('folder-dialog');
    if (!d || d.hidden) return false;
    if (dialog.saving) return true;
    d.hidden = true;
    syncScrim();
    var back = dialog.returnFocus;
    dialog.returnFocus = null;
    if (back && back.focus && document.contains(back)) back.focus();
    return true;
  }

  function submitFolderForm(e) {
    if (e) e.preventDefault();
    if (dialog.picking || dialog.saving) return;
    var name = $('folder-name'), path = $('folder-path'), err = $('folder-error'), btn = $('folder-submit');
    var n = name.value, p = path.value.trim();
    if (!p || (dialog.creating && !n.trim())) {
      err.textContent = !p ? '请填写文件夹路径。' : '请填写文件夹名称。';
      err.hidden = false;
      (!p ? path : name).focus();
      return;
    }
    err.hidden = true;
    dialog.saving = btn.disabled = $('folder-cancel').disabled = $('folder-browse').disabled = true;
    var done = function () { dialog.saving = btn.disabled = $('folder-cancel').disabled = $('folder-browse').disabled = false; };
    var request = dialog.creating ? api('POST', '/api/workspaces/create', { name: n, parent: p }).then(function (w) {
      if (!w || !w.id) throw new Error('创建失败，请检查文件夹。');
      S.workspaces.push(w);
      setWorkspace(w.id);
      toast('已创建「' + w.name + '」', 'info');
    }) : addFolder(n.trim(), p);
    return request.then(function () {
      done();
      dialog.returnFocus = null;
      closeFolderDialog();
      closeDrawers();
      if (S.route === 'home') $('home-input').focus();
    }, function (ex) {
      done();
      err.textContent = (ex && ex.message) || '操作失败，请检查位置和权限。';
      err.hidden = false;
    });
  }

  /** 对话框里按 Tab 不跑出去。 */
  function trapTab(e, box) {
    if (e.key !== 'Tab') return;
    var f = Array.prototype.filter.call(box.querySelectorAll('button, input, select, textarea, a[href]'), function (x) { return !x.disabled && !x.hidden; });
    if (!f.length) return;
    var first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  /** 遮罩：抽屉、命令面板、对话框任何一个开着就显示。 */
  function syncScrim() {
    var b = document.body.classList;
    var on = b.contains('show-left') || b.contains('show-right') ||
      !!($('palette') && !$('palette').hidden) || !!($('folder-dialog') && !$('folder-dialog').hidden) ||
      !!($('keys-dialog') && !$('keys-dialog').hidden);
    show($('scrim'), on);
  }

  function renderTaskList() {
    drawTaskList();
    slideNav();          // 版本 25：选中的那一项的框滑过去
  }

  function isArchived(s) {
    return !!(s && s.meta && s.meta.archived && (s.status === 'done' || s.status === 'cancelled'));
  }

  function drawTaskList() {
    var box = $('task-list');
    if (!box) return;
    var prior = box.querySelector('.task-archive'), scope = S.wsId + '/' + S.mode;
    clear(box);
    if (!S.wsId) return;
    if (S.search.q) { renderSearchResults(box); return; }
    box.setAttribute('aria-label', '对话列表');
    if (S.listLoading) return;      // 刚换了模式，列表还在路上：先空着，免得闪一下"还没有对话"
    var list = sessionsForMode(S.sessions, S.mode);
    if (!list.length) {
      box.appendChild(h('p', { class: 'list-empty', text: inFolder() && S.defaultWs != null ? '这个文件夹里还没有对话。'
        : S.mode === 'hspace' ? '还没有 ' + modeName('hspace') + ' 的对话。' : '还没有对话。' }));
      return;
    }
    var now = Date.now(), archived = list.filter(isArchived);
    groupSessions(list.filter(function (s) { return !isArchived(s); }), now).forEach(function (g) {
      box.appendChild(h('div', { class: 'list-caption list-group', text: g.label }));
      g.items.forEach(function (s) { box.appendChild(taskItem(s, now)); });
    });
    if (archived.length) {
      var show = prior && prior.dataset.scope === scope ? prior.open :
        archived.some(function (s) { return s.id === S.sid; });
      box.appendChild(h('details', { class: 'task-archive', open: show, dataset: { scope: scope },
        on: { toggle: slideNav } },
        h('summary', { text: '已归档 · ' + archived.length }),
        archived.map(function (s) { return taskItem(s, now); })));
    }
  }

  /** 侧栏的一项：标题；右边平时是时间，等你处理、正在做、出错时换成一个小圆点（悬停看文字）。 */
  function taskItem(s, now) {
    var st = s.status || 'idle';
    var cur = s.id === S.sid;
    var reason = s.meta && s.meta.reason ? s.meta.reason : '';
    var stText = statusText(st, s.meta) + (st === 'paused' && reason === '程序重启' ? '（中断）' : '');
    var need = needsAttention(st) || (st === 'done' && !!verificationText(s.meta));
    var mark = need ? 'need' : isActive(st) ? 'running' : st === 'failed' ? 'failed' : '';
    var title = s.title || '未命名对话';
    return h('a', {
      class: 'task-item' + (need ? ' needs-you' : '') + (cur ? ' is-current' : ''),
      href: taskHref(s.id, S.modes.length ? sessionMode(s) : ''),
      'aria-current': cur ? 'page' : null,
      title: title + (mark ? '（' + stText + '）' : '')
    },
      h('span', { class: 'ti-title', text: title }),
      mark ? h('span', { class: 'ti-dot is-' + mark }, h('span', { class: 'sr-only', text: stText }))
        : h('span', { class: 'ti-time', text: listTime(s.updated, now) }));
  }

  /* ---------------- 搜索以前的对话 ---------------- */

  function onSearchInput() {
    var input = $('task-search');
    var q = searchQuery(input ? input.value : '');
    var st = S.search;
    if (st.timer) { clearTimeout(st.timer); st.timer = null; }
    if (!q) { resetSearch(false); renderTaskList(); return; }
    if (q === st.q && st.ws === S.wsId && (st.hits || st.loading)) return;
    st.q = q;
    st.loading = true;
    st.error = '';
    st.seq++;            // 让还在路上的旧请求作废
    renderTaskList();
    st.timer = setTimeout(function () { st.timer = null; runSearch(); }, 300);
  }

  function runSearch() {
    var st = S.search;
    if (!st.q || !S.wsId) return;
    var my = ++st.seq, wsId = S.wsId;
    st.loading = true;
    api('GET', apiUrl('/api/search', { q: st.q, workspace: wsId, mode: S.mode })).then(function (d) {
      if (my !== st.seq) return;
      var r = normalizeHits(d);
      st.hits = r.hits;
      st.note = r.note;
      st.loading = false;
      st.ws = wsId;
      renderTaskList();
    }, function (e) {
      if (my !== st.seq) return;
      st.hits = [];
      st.note = '';
      st.loading = false;
      st.ws = wsId;
      st.error = (e && e.message) || '没有查成。';
      renderTaskList();
    });
  }

  function resetSearch(clearInput) {
    var st = S.search;
    if (st.timer) { clearTimeout(st.timer); st.timer = null; }
    st.seq++;
    st.q = ''; st.hits = null; st.note = ''; st.error = ''; st.loading = false; st.ws = null;
    var input = $('task-search');
    if (clearInput && input) input.value = '';
  }

  function renderSearchResults(box) {
    var st = S.search;
    box.setAttribute('aria-label', '搜索结果');
    var hits = st.hits || [];
    box.appendChild(h('p', { class: 'list-empty search-status', role: 'status', text: searchStatusText(st) }));
    hits.forEach(function (x) {
      var cur = x.session_id === S.sid;
      var item = h('a', {
        class: 'task-item search-hit' + (cur ? ' is-current' : ''),
        href: taskHref(x.session_id, S.mode),
        'aria-current': cur ? 'page' : null,
        title: x.title
      },
        h('span', { class: 'ti-title', text: x.title }),
        h('span', { class: 'ti-meta' },
          h('span', { class: 'ti-time', text: shortDate(x.date) }),
          x.matches.length ? h('span', { class: 'ti-time', text: x.matches.length + ' 处' }) : null));
      x.matches.slice(0, 2).forEach(function (m) {
        var snip = h('span', { class: 'hit-snip' });
        if (m.role) snip.appendChild(h('span', { class: 'hit-role', text: m.role + '：' }));
        highlightParts(m.snippet, st.q).forEach(function (part) {
          snip.appendChild(part.hit ? h('mark', { text: part.t }) : document.createTextNode(part.t));
        });
        item.appendChild(snip);
      });
      box.appendChild(item);
    });
  }

  function focusSearch() {
    if ((window.innerWidth || 1400) <= 760 && !document.body.classList.contains('show-left')) toggleDrawer('left');
    var input = $('task-search');
    if (input) { input.focus(); input.select(); }
  }

  /* ---------------- 导出对话记录 ---------------- */

  function exportTask() {
    if (!S.sid || S.busy.exporting) return;
    var sid = S.sid;
    var fallback = clip((S.view && S.view.title) || '对话记录', 40) + '.md';
    S.busy.exporting = true;
    toast('正在导出对话记录…', 'info');
    function done() { delete S.busy.exporting; }
    return fetchDownload(exportUrl(sid, S.token), fallback).then(done, function (e) { done(); throw e; });
  }

  // 先检查响应，备份丢失或权限变化时显示原因，避免把错误页保存成办公文件。
  function fetchDownload(url, fallback) {
    return fetch(url, { headers: { 'X-Token': S.token }, cache: 'no-store' }).then(function (r) {
      if (!r.ok) {
        return r.text().then(function (t) {
          var d = null;
          try { d = t ? JSON.parse(t) : null; } catch (e) { d = null; }
          throw new Error(apiErrorMessage(r.status, d));
        });
      }
      var name = dispositionName(r.headers.get('Content-Disposition'), fallback);
      return r.blob().then(function (b) { saveBlob(b, name); });
    }, function () {
      throw new Error('连不上 Agent 程序。它可能已经关闭，请重新运行启动脚本。');
    });
  }

  function setArchived(sid, value) {
    return api('PATCH', '/api/sessions/' + encodeURIComponent(sid), { archived: value }).then(function () {
      toast(value ? '已归档，仍可搜索这段对话。' : '已移回对话列表。', 'info',
        value ? { label: '撤销', run: function () { return setArchived(sid, false); } } : null);
      return loadSessions();
    });
  }

  /** 对话标题旁的"⋯"：取消正在做的事、导出记录、归档、删除。 */
  function openTaskMenu(btn) {
    var v = S.view;
    if (!v || !S.sid) return;
    var st = v.status || 'idle', sid = S.sid;
    var session = S.sessions.find(function (s) { return s.id === sid; });
    openPop('task-menu', btn, function (m) {
      if (isActive(st) || st === 'paused') {
        m.appendChild(menuItem('取消对话里正在做的事', '已经做完的步骤和文件会保留', function () { return control('cancel'); }));
      }
      m.appendChild(menuItem(S.busy.exporting ? '正在导出…' : '导出对话记录', '存成一个 Markdown 文件', function () { return exportTask(); }));
      m.appendChild(menuItem(rightShown() ? '收起计划与成品' : '查看计划与成品', '', function () { toggleRight(); }));
      m.appendChild(menuItem('执行轨迹', '查看各轮操作、读取记录与分工', function () { openTrace(); }));
      m.appendChild(h('div', { class: 'menu-sep', role: 'separator' }));
      if (session && (st === 'done' || st === 'cancelled') && !v.queue.length) {
        var archived = isArchived(session);
        m.appendChild(menuItem(archived ? '移回对话列表' : '归档对话', archived ? '' : '保留记录，随时可以移回',
          function () { return setArchived(sid, !archived); }));
      }
      m.appendChild(menuItem('删除这个对话', '做出来的文件不会被删除', function () { return deleteTask(); }, true));
    });
  }

  // 执行轨迹按需从账本装载。打开时不会订阅工具内容、唤醒子代理或重放指令。
  function openTrace() {
    var sid = S.sid, previous = document.activeElement;
    var dlg = $('trace-dialog');
    if (!sid || !S.view || !dlg || dlg.open) return;
    if (dlg.onclose) dlg.onclose(); // 上一次的 close 还没派发，先取消旧的刷新
    var data, tab = 'events', focusSeq = 0, limit = 80, group = 0, timer, controller, version = 0, signature;
    clear(dlg);
    var button = function (label, symbol, fn, key) {
      return h('button', { type: 'button', id: key, class: 'btn btn-icon btn-ghost', title: label, 'aria-label': label,
        on: { click: fn } }, icon(symbol, 16));
    };
    function alive() { return dlg.open && S.sid === sid && S.route === 'task'; }
    function close() { if (dlg.open) dlg.close(); }
    var turn = h('select', { id: 'trace-turn', 'aria-label': '查看对话轮次', on: { change: function () {
      group = 0; focusSeq = 0; limit = 80;
      search.value = ''; filter.value = 'all';
      load(Number(turn.value), false);
    } } });
    var hot = h('span', { class: 'trace-now' });
    var refresh = button('刷新轨迹', 'reload', function () { load(Number(turn.value), false); }, 'trace-refresh');
    var copy = button('复制排查摘要（不含文件名和正文）', 'copy', function () {
      if (!data) return;
      copyText(traceDigest(data)).then(function () { info.textContent = '已复制统计，不含文件名和正文'; },
        function () { info.textContent = '未能访问剪贴板'; });
    }, 'trace-copy');
    var top = h('div', { class: 'trace-head' },
      h('h2', { id: 'trace-title' }, icon('trace', 19), '执行轨迹'), turn, hot,
      h('div', { class: 'trace-btns' }, refresh, copy, button('关闭执行轨迹', 'x', close, 'trace-close')));
    var tabs = h('div', { class: 'trace-nav', role: 'group', 'aria-label': '查看范围' });
    var stat = h('div', { class: 'trace-stats' });
    var hint = h('div', { class: 'trace-hint', hidden: true });
    var errorBox = h('div', { class: 'trace-error', role: 'alert', hidden: true });
    var search = h('input', { type: 'search', id: 'trace-search', 'aria-label': '搜索轨迹', placeholder: '搜索文件、操作或状态',
      autocomplete: 'off', on: { input: find } });
    var filter = h('select', { id: 'trace-filter', 'aria-label': '筛选事件', on: { change: find } },
      [['all','全部事件'],['attention','需关注'],['tool','工具操作'],['approval','审批'],['model','模型与摘要']].map(function (v) {
        return h('option', { value: v[0], text: v[1] });
      }));
    var scope = h('button', { type: 'button', class: 'trace-scope', hidden: true, title: '清除分组筛选',
      on: { click: function () { group = 0; find(); } } });
    var bar = h('div', { class: 'trace-bar' }, tabs,
      h('div', { class: 'trace-query' }, h('label', { class: 'trace-find' }, icon('search', 15), search), filter));
    var list = h('div', { class: 'trace-list', tabindex: '0', 'aria-label': '轨迹条目', role: 'region' });
    var aside = h('aside', { class: 'trace-inspect', 'aria-label': '节点详情' });
    var main = h('div', { class: 'trace-body' }, list, aside);
    var info = h('span', { role: 'status', text: '正在读取本地记录…' });
    var foot = h('footer', { class: 'trace-foot' }, scope, info,
      h('button', { type: 'button', class: 'btn btn-sm', text: '回到对话', on: { click: close } }));
    var tabButtons = {};
    [['events','时间线'],['files','文件'],['groups','分工']].forEach(function (pair) {
      var id = pair[0], b = h('button', { class: 'trace-tab', type: 'button', id: 'trace-' + id, 'aria-pressed': String(tab === id),
        on: { click: function () { switchTab(id); } } }, pair[1], h('span', { class: 'trace-badge' }));
      tabButtons[id] = b; tabs.appendChild(b);
    });
    append(dlg, [top, stat, hint, bar, errorBox, main, foot]);
    dlg.onclose = function () {
      if (dlg.open) return;
      clearTimeout(timer); version++;
      if (controller) controller.abort();
      dlg.onclick = dlg.onclose = null;
      clear(dlg);
      // 浏览器通常已经还原了焦点。close 延后派发，不能抢走用户刚开始输入的“继续”。
      if (document.activeElement === document.body && previous && previous.isConnected && S.sid === sid) previous.focus();
    };
    dlg.onclick = function (e) {
      if (e.target === dlg && !inside(dlg.getBoundingClientRect(), e)) close();
    };
    function inside(rect, e) {
      return e.clientX >= rect.left && e.clientX <= rect.right && e.clientY >= rect.top && e.clientY <= rect.bottom;
    }
    dlg.showModal();
    load(0, false);

    function find() {
      if (!data) return;
      limit = 80; focusSeq = 0; list.scrollTop = 0; renderList();
    }
    function switchTab(id, selectedGroup) {
      if (!data) return;
      tab = id; group = selectedGroup || 0;
      Object.keys(tabButtons).forEach(function (key) { tabButtons[key].setAttribute('aria-pressed', String(key === tab)); });
      search.value = ''; filter.value = 'all'; find();
    }
    function load(value, background) {
      var n = ++version;
      clearTimeout(timer);
      if (controller) controller.abort();
      controller = new AbortController();
      if (!background) {
        show(errorBox, false); turn.disabled = true; refresh.disabled = true;
        info.textContent = '正在读取本地记录…';
        if (data && value !== data.turn) {
          clear(list); clear(aside); clear(stat); hot.textContent = ''; show(hint, false);
          data = null; copy.disabled = true;
        }
      }
      api('GET', '/api/sessions/' + encodeURIComponent(sid) + '/trace' + (value ? '?turn=' + value : ''), undefined, controller.signal)
        .then(function (result) {
          if (!alive() || n !== version) return;
          show(errorBox, false);
          var sig = JSON.stringify(result);
          if (background && signature === sig) return;
          var changed = !data || data.turn !== result.turn;
          data = result; signature = sig;
          if (changed) { focusSeq = 0; group = 0; limit = 80; list.scrollTop = 0; }
          if (!background || turn.options.length !== data.turns.length) {
            clear(turn);
            data.turns.forEach(function (r, i) {
              var label = '第 ' + (i+1) + ' 轮' + (r.attachments ? ' · ' + r.attachments + ' 份附件' : '') +
                (i+1 === data.turns.length ? ' · 最新' : '');
              turn.appendChild(h('option', { value: r.seq, text: label }));
            });
          }
          turn.value = String(data.turn);
          drawOverview(); renderList(background);
        }, function () {
          if (!alive() || n !== version) return;
          errorBox.textContent = data ? '刷新失败，当前显示上一次读取的记录。' : '暂时无法读取这轮记录。请检查本机连接后刷新。';
          show(errorBox, true);
          info.textContent = '未能刷新记录';
        }).finally(function () {
          if (n !== version || !alive()) return;
          refresh.disabled = false; turn.disabled = !turn.options.length; copy.disabled = !data;
          if (data && data.current && (data.status === 'paused' || isActive(data.status))) {
            timer = setTimeout(watch, 3200);
          }
        });
    }
    function watch() {
      if (!alive() || !S.view) return;
      if (!document.hidden && (data.status === 'running' || S.view.status !== data.status || S.view.queue.length !== data.queue)) {
        load(data.turn, true);
      } else timer = setTimeout(watch, 3200);
    }
    function drawOverview() {
      var t = traceNumbers(data);
      var state = data.status === 'done' ? '本轮结束' : (data.status ? statusText(data.status) : '历史记录');
      hot.textContent = state;
      hot.className = 'trace-now' + (data.status === 'running' ? ' running' : '');
      var values = [['工具操作', groupNum(t.tools)], ['文件待核对', t.gaps + ' / ' + t.files],
        ['保存摘要', t.summaries], ['重试', t.retries],
        ['累计 token', groupNum(data.usage.prompt + data.usage.completion)]];
      clear(stat);
      values.forEach(function (x, i) {
        stat.appendChild(h('div', { title: i === 4 ? '本轮主对话与各组的输入和输出 token 合计，不代表当前上下文占用' : null },
          h('span', { text: x[0] }), h('strong', { text: x[1] })));
      });
      hint.textContent = traceAdvice(data); show(hint, !!hint.textContent);
      hint.classList.toggle('caution', !!t.unknown);
      [['events',data.events.length],['files',t.files],['groups',t.groups]].forEach(function (x) {
        tabButtons[x[0]].querySelector('span').textContent = x[1];
      });
    }
    function clock(ts) {
      var stamp = new Date(ts * 1000);
      function pad(k) { return k < 10 ? '0' + k : String(k); }
      return [stamp.getHours(),stamp.getMinutes(),stamp.getSeconds()].map(pad).join(':');
    }
    function chip(text, tone) { return h('span', { class: 'trace-chip' + (tone ? ' ' + tone : ''), text: text }); }
    function elapsed(ms) {
      if (typeof ms !== 'number') return '';
      return ms < 1000 ? ms + ' ms' : ms < 60000 ? (ms/1000).toFixed(1) + ' 秒' : formatElapsed(ms/1000);
    }
    function eventInfo(row) {
      if (row.kind === 'artifact') return row.name + (row.version ? ' · v' + row.version : '');
      if (row.kind === 'split') return row.count + ' 组' + (row.parallel ? ' · 最多同时 ' + row.parallel + ' 组' : '');
      if (row.kind === 'retry') return row.http ? 'HTTP ' + row.http : '连接或请求重试';
      if (row.name) return row.name;
      if (row.prompt || row.completion) return groupNum(row.prompt + row.completion) + ' tokens';
      return row.kind === 'tool' && Object.prototype.hasOwnProperty.call(TOOLS, row.tool) ? '' : (row.tool || '');
    }
    function pair(key, value) {
      if (value === null || value === undefined || value === '') return;
      aside.appendChild(h('div', { class: 'trace-pair' }, h('span', { text: key }), h('b', { text: value })));
    }
    function inspect(row) {
      clear(aside);
      aside.appendChild(h('h3', { text: traceLabel(row) }));
      if (row.name) aside.appendChild(h('p', { class: 'trace-subject', text: row.name }));
      pair('归属', row.group ? '第 ' + row.group + ' 组' : '主对话');
      pair('时间', clock(row.ts));
      pair('状态', traceState(row));
      pair('工具', row.tool);
      if (row.nested) pair('来源', '组合调用');
      if (row.batch) pair('调度', '同批独立读取');
      if (row.code) pair('错误码', row.code);
      if (row.risk && row.risk !== 'none') pair('权限类别', riskLabel(row.risk));
      pair('用时', elapsed(row.elapsed_ms));
      pair('文件版本', row.version ? 'v' + row.version : '');
      if (row.http) pair('服务响应', 'HTTP ' + row.http);
      if (row.count) pair('分组数', row.count);
      if (row.parallel) pair('并发上限', row.parallel);
      if (row.prompt || row.completion) {
        pair('输入 token', groupNum(row.prompt)); pair('输出 token', groupNum(row.completion));
      }
      if (row.inherited) pair('来源', '继承自原对话');
      pair('记录序号', row.seq + (row.end_seq ? ' → ' + row.end_seq : ''));
      var note = '';
      if (row.state === 'unknown' || row.state === 'missing') note = '没有确认操作结果。请先检查文件或页面现状，避免重复写入或提交。';
      else if (row.state === 'recorded') note = '本机已保存操作结果，等待对话接收回执。';
      else if (row.kind === 'approval' && row.state === 'awaiting') note = '请在原对话的审批卡上核对内容。这里不能代为批准。';
      else if (row.kind === 'summary') note = row.state === 'skipped' ? '这次没有保存摘要。请查看对话内的提示。' : '已保存上下文摘要。整理前的文件记录仍可在这里查看。';
      else if (row.kind === 'tool' && row.state === 'done') note = '工具返回成功。请在“文件”中核对读取范围，重要数值仍需对照原件。';
      else if (row.kind === 'retry') note = '客户端记录了一次重试。请看后续事件确认是否恢复。';
      else if (row.attention) note = '请结合后续记录及原对话核对。这条记录可能已经处理。';
      else note = '此处只显示已保存的运行信息。对话和文件正文保留在原位置。';
      aside.appendChild(h('p', { class: 'trace-caption', text: note }));
    }
    function renderList(keep) {
      var oldTop = list.scrollTop, oldFocus = keep && list.contains(document.activeElement) ? document.activeElement.dataset.point : '';
      var n = traceNumbers(data), q = search.value.trim().toLowerCase(), items = [];
      clear(list); clear(aside);
      show(filter, tab === 'events'); show(scope, !!group);
      scope.textContent = group ? '第 ' + group + ' 组 ×' : '';
      main.setAttribute('data-tab', tab);
      if (tab === 'events') {
        items = traceRows(data.events, filter.value, q, group);
        var row = items.find(function (r) { return r.seq === focusSeq; }) || items[0];
        show(aside, !!row);
        if (row) { focusSeq = row.seq; inspect(row); }
        items.slice(0, limit).forEach(function (r) {
          var btn = h('button', { type: 'button', class: 'trace-point' + (r.attention ? ' attention' : ''),
            'aria-pressed': String(focusSeq === r.seq), dataset: { point: String(r.seq) },
            on: { click: function () {
              focusSeq = r.seq;
              var current = list.querySelector('[aria-pressed="true"]');
              if (current) current.setAttribute('aria-pressed','false');
              btn.setAttribute('aria-pressed','true'); inspect(r);
            } } }, h('time', { text: clock(r.ts) }), h('i', { 'aria-hidden': 'true' }),
            h('span', { class: 'trace-event' }, h('strong', { text: traceLabel(r) }),
              r.group ? h('span', { class: 'trace-tag', text: '第 ' + r.group + ' 组' }) : null,
              h('small', { text: eventInfo(r) })),
            h('span', { class: 'trace-state', text: traceState(r) || elapsed(r.elapsed_ms) }));
          list.appendChild(btn);
        });
      } else if (tab === 'files') {
        show(aside, false);
        list.appendChild(h('p', { class: 'trace-caption', text: '按本轮已保存的回执查看。分组交回后计入主对话。收到内容不代表识读准确，抽查时也可能留有未读部分。' }));
        items = data.files.filter(function (f) { return !q || [f.name,f.detail,f.gap ? '待核对' : '有记录'].join(' ').toLowerCase().indexOf(q) >= 0; });
        items.slice(0, limit).forEach(function (f) {
          var link = data.events.some(function (r) { return r.name === f.name; });
          var details = [f.detail];
          if (f.segments) details.push(groupNum(f.segments) + ' 段记录');
          if (f.chars) details.push(groupNum(f.chars) + ' 个字符');
          if (f.viewed) details.push('已返回页图 ' + f.viewed + ' / ' + f.pages);
          else if (f.pages && f.detail.indexOf('全部') < 0) details.push('文档共 ' + f.pages + ' 页');
          list.appendChild(h('div', { class: 'trace-file' }, icon('file',17),
            h('div', { class: 'trace-file-copy' }, h('strong', { text: f.name }), h('small', { text: details.join(' · ') })),
            chip(f.gap ? '待核对' : '有记录', f.gap ? 'warn' : ''),
            link ? button('查找同名操作 ' + f.name, 'search', function () {
              switchTab('events'); search.value = f.name; find();
            }) : null));
        });
      } else {
        show(aside, false);
        if (n.groups) list.appendChild(h('p', { class: 'trace-caption',
          text: '已结束 ' + n.finishedGroups + ' / ' + n.groups + ' 组' + (data.parallel ? '，并发上限 ' + data.parallel + ' 组' : '') +
            '。点击分组查看执行轨迹。分组结束后还需要主对话汇总核对。' }));
        items = data.groups.filter(function (g) {
          return !q || ['第 ' + g.number + ' 组',statusText(g.status)].concat(g.files).join(' ').toLowerCase().indexOf(q) >= 0;
        });
        var grid = h('div', { class: 'trace-board' });
        items.slice(0, limit).forEach(function (g) {
          var names = g.files.join('、');
          grid.appendChild(h('button', { type: 'button', class: 'trace-group', dataset: { point: String(g.number) },
            on: { click: function () { switchTab('events', g.number); } } },
            h('div', { class: 'trace-group-top' }, h('strong', { text: '第 ' + g.number + ' 组' }),
              chip(g.status === 'done' ? '已结束' : statusText(g.status), g.status === 'running' ? 'active' :
                (g.status === 'failed' || g.status === 'paused') ? 'warn' : '')),
            h('p', { title: names, text: names || (g.items ? g.items + ' 条记录' : '独立分工') }),
            h('div', { class: 'trace-group-end' }, g.tools + ' 次工具操作', g.alerts ? ' · ' + g.alerts + ' 条需关注' : '', icon('chevron',14))));
        });
        if (items.length) list.appendChild(grid);
      }
      if (!items.length) {
        var message = q || group || (tab === 'events' && filter.value !== 'all') ? '没有匹配的记录' :
          tab === 'groups' ? (n.groups ? '分组尚未开始' : '这一轮没有分组') :
            tab === 'files' ? '这一轮没有读取记录' : '尚无执行记录';
        list.appendChild(h('div', { class: 'trace-empty', text: message }));
      }
      if (items.length > limit) list.appendChild(h('button', { type: 'button', class: 'btn btn-ghost btn-sm trace-next',
        text: '再显示 ' + Math.min(80, items.length-limit) + ' 项', on: { click: function () {
          var last = limit; limit += 80; renderList(true);
          var next = list.querySelectorAll('.trace-point,.trace-group,.trace-file')[last];
          if (next) { next.tabIndex = -1; next.focus(); }
        } } }));
      info.textContent = (items.length > limit ? '显示 ' + limit + ' / ' : '显示 ') + items.length + ' 项' +
        (n.alerts ? ' · 本轮 ' + n.alerts + ' 条需关注' : '') + (data.current && data.status === 'running' ? ' · 自动刷新中' : '');
      if (keep) {
        list.scrollTop = oldTop;
        if (oldFocus) {
          var previousRow = list.querySelector('[data-point="' + oldFocus + '"]');
          if (previousRow) previousRow.focus({ preventScroll:true });
        }
      }
    }
  }

  function saveBlob(blob, name) {
    var url = URL.createObjectURL(blob);
    var a = h('a', { href: url, download: name, hidden: true });
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { if (a.parentNode) a.parentNode.removeChild(a); URL.revokeObjectURL(url); }, 10000);
  }

  function updateDocTitle() {
    var n = S.sessions.filter(function (s) { return s.status === 'waiting_approval' || s.status === 'waiting_input'; }).length;
    var base = (S.info && S.info.name) || 'Agent';
    var title = S.route === 'task' && S.view ? (S.view.title || '对话') + ' - ' + base
      : S.route === 'page' ? ((PAGES[parseHash(location.hash).path.split('/')[0]] || {}).title || '') + ' - ' + base : base;
    document.title = (n ? '（' + n + ' 件事等你）' : '') + title;
    // 窄窗口顶栏：对话页写标题；新对话页写现在在哪个模式
    setText($('mobile-title'), S.route === 'task' && S.view ? S.view.title : S.route === 'home' && S.modes.length ? modeName(S.mode) : '');
  }

  /* ---------------- 事件流 ---------------- */

  function connectEvents() {
    if (S.es) { try { S.es.close(); } catch (e) { /* 忽略 */ } S.es = null; }
    if (typeof EventSource === 'undefined') { toast('这个浏览器不支持实时更新，请换用新版 Chrome 或 Edge。'); return; }
    var es;
    try {
      // 空账本的游标是 0。省略它会漏掉取到启动快照后、事件流连上前提交的第一条记录。
      es = new EventSource(apiUrl('/api/events', { since: S.lastSeq, t: S.token }));
    } catch (e) { scheduleReconnect(); return; }
    S.es = es;
    es.onopen = function () {
      refreshSettings();
      if (S.esFails > 0) {
        if (S.esFails >= 2) toast('已重新连上。', 'info');
        // 断线期间可能漏了事件（尤其是还没收到过任何 seq 时），重新拉一次最稳妥
        if (S.sid) reloadTask(false).then(null, function () {});
        loadSessions().then(null, function () {});
        if (WEB.sid) webConnect(WEB.sid);
      }
      S.esFails = 0;
      setConn(true);
    };
    es.onmessage = function (m) {
      var ev;
      try { ev = JSON.parse(m.data); } catch (e) { return; }
      try { handleEvent(ev); } catch (e) { if (window.console) console.error(e); }
    };
    es.onerror = function () {
      try { es.close(); } catch (e) { /* 忽略 */ }
      if (S.es === es) S.es = null;
      S.esFails++;
      if (S.esFails >= 2) setConn(false);
      scheduleReconnect();
    };
  }

  function scheduleReconnect() {
    if (S.esTimer) return;
    var wait = Math.min(15000, 800 * Math.pow(2, Math.min(S.esFails, 5)));
    S.esTimer = setTimeout(function () { S.esTimer = null; connectEvents(); }, wait);
  }

  var connEl = null;
  function setConn(ok) {
    if (ok) { if (connEl && connEl.parentNode) connEl.parentNode.removeChild(connEl); connEl = null; return; }
    if (connEl) return;
    connEl = h('div', { class: 'conn-lost', role: 'status', text: '和 Agent 程序的连接断了，正在重连。如果一直连不上，请重新运行启动脚本。' });
    document.body.appendChild(connEl);
  }

  function handleEvent(ev) {
    if (!ev || typeof ev !== 'object') return;
    if (typeof ev.seq === 'number' && ev.seq > S.lastSeq) S.lastSeq = ev.seq;
    // 资料库的收录进度：不属于任何对话
    if (ev.type === 'settings_changed') { refreshSettings(); return; }
    if (ev.type === 'kb_progress') { onKbProgress(ev.payload && typeof ev.payload === 'object' ? ev.payload : ev); return; }
    if (ev.type === 'kb_cards') { onKbCards(ev.payload && typeof ev.payload === 'object' ? ev.payload : ev); return; }
    var sid = ev.session_id || ev.sid;
    if (ev.type === 'browser_view') { onBrowserView(sid, ev.payload && typeof ev.payload === 'object' ? ev.payload : {}); return; }
    if (sid && sid === S.sid) webOnEvent(ev);
    if (ev.type !== 'assistant_delta') {
      var before = null;
      for (var i = 0; i < S.sessions.length; i++) if (S.sessions[i].id === sid) { before = S.sessions[i].status; break; }
      var r = applyListEvent(S.sessions, ev);
      // 子代理的任务不在列表里，同一个任务只为它刷新一次列表
      if (r.unknown && sid && !S.unknownSeen[sid]) { S.unknownSeen[sid] = true; refreshListSoon(); }
      if (r.changed) markDirty('list');
      if (ev.type === 'status' && before !== null && ev.payload) systemNotify(sid, before, ev.payload.status);
      if (ev.type === 'status' && sid !== S.sid && before !== null && ev.payload) {
        var st = ev.payload.status;
        if ((st === 'waiting_approval' || st === 'waiting_input') && before !== st) {
          var s = S.sessions.filter(function (x) { return x.id === sid; })[0];
          toast('「' + clip((s && s.title) || '对话', 20) + '」' + statusText(st) + '。', 'info',
            { label: '去看看', run: function () { go('#/task/' + encodeURIComponent(sid)); } });
        }
      }
    }
    if (sid && sid === S.sid && S.view) {
      if (S.loading) { S.buffer.push(ev); return; }
      reduceEvent(S.view, ev);
      markDirty('task');
      if (ev.type === 'question' && ev.payload && ev.payload.kind === 'human_check' && !(WEB.open && webHere())) setWebOpen(true, false);
      // 版本 40：这一轮停下来了（做完、暂停、出错），光标要是哪儿都不在，放回输入框，接着说不用先点一下
      if (ev.type === 'status' && ev.payload && /^(done|paused|error|failed|cancelled|idle)$/.test(str(ev.payload.status))) {
        setTimeout(function () { focusComposer(); }, 60);
      }
    }
  }

  /* ---- 系统通知（版本 21）：做完了、等你处理时，页面不在眼前就弹一条。开关记在这台电脑的浏览器里 ---- */
  function notifyOn() {
    try { return window.localStorage.getItem('ca.notify') === '1' && typeof Notification !== 'undefined' && Notification.permission === 'granted'; }
    catch (e) { return false; }
  }

  function systemNotify(sid, before, status) {
    var s = S.sessions.filter(function (x) { return x.id === sid; })[0];
    var n = notifyFor({ enabled: notifyOn(), before: before, status: status, title: s && s.title, meta: s && s.meta,
      visible: !document.hidden && (typeof document.hasFocus !== 'function' || document.hasFocus()), here: sid === S.sid });
    if (!n) return;
    try {
      var note = new Notification(n.title, { body: n.body, tag: 'ca-' + sid });
      note.onclick = function () { try { window.focus(); } catch (e) {} go('#/task/' + encodeURIComponent(sid)); note.close(); };
    } catch (e) { /* 有的浏览器不让页面直接弹：不弹就是了 */ }
  }

  function markDirty(part) {
    S.dirty[part] = true;
    if (S.rafPending) return;
    S.rafPending = true;
    var raf = window.requestAnimationFrame || function (f) { return setTimeout(f, 16); };
    raf(flush);
  }

  function flush() {
    S.rafPending = false;
    var d = S.dirty;
    S.dirty = {};
    try {
      if (d.list) { renderTaskList(); updateDocTitle(); }
      if (d.task && S.view && S.route === 'task') renderTask();
    } catch (e) {
      if (window.console) console.error(e);
      if (Date.now() - S.lastRenderError > 5000) { S.lastRenderError = Date.now(); toast('界面更新出错：' + (e.message || e)); }
    }
  }

  /* ---------------- 任务 ---------------- */

  function openTask(sid) {
    if (SL.resumePick && SL.resumePick.sid !== sid) {
      dismissResumeTip();
      SL.resumePick = null;
    }
    if (S.sid !== sid) {
      S.rendered = {};
      S.tlLive = null;
      S.open = {};
      S.preview = null;
      clear($('timeline'));
    }
    switchDraft('composer', 'session/' + sid);
    var switched = S.sid !== sid;
    var betweenTasks = switched && S.route === 'task';
    S.sid = sid;
    showView('task');
    if (betweenTasks) { enterView($('timeline')); setTimeout(function () { focusComposer('view'); }, 0); }
    if (switched) { webOnTask(sid); autosize($('composer-input')); }
    if (!S.view || S.view.sid !== sid) {
      S.view = newView({ id: sid });
      var s = S.sessions.filter(function (x) { return x.id === sid; })[0];
      if (s) {
        S.view.title = s.title || '';
        S.view.status = s.status || 'idle';
        S.view.turnSeq = s.turn_seq;
        if (s.stopping && s.status !== 'waiting_input' && !S.stopping[sid]) stopTask('composer', true).catch(report);
      }
    }
    renderTask();
    if (S.prefill && S.prefill.sid === sid) {
      var pin = $('composer-input');
      if (pin) { pin.value = S.prefill.text; try { pin.dispatchEvent(new Event('input', { bubbles: true })); pin.focus(); } catch (e) { /* 忽略 */ } }
      S.prefill = null;
    }
    return reloadTask(true);
  }

  function reloadTask(scrollEnd) {
    var sid = S.sid;
    if (!sid) return Promise.resolve();
    // 同一会话也会并发加载。停止确认触发的刷新完成后，早先的长历史不能重新显示“运行中”。
    var ticket = S.taskLoad = {};
    var scopeEdits = S.scopeEdits || 0;      // 这次加载发出去以后，用户有没有又改过“查哪些资料库”（见下面 keepScope）
    S.loading = true;
    S.buffer = [];
    return api('GET', '/api/sessions/' + encodeURIComponent(sid)).then(function (d) {
      if (S.sid !== sid || S.taskLoad !== ticket) return;
      d = d || {};
      var session = d.session || { id: sid };
      if (!session.id) session.id = sid;
      // 如果任务不在当前文件夹，切过去，免得左栏对不上
      if (session.workspace_id && session.workspace_id !== S.wsId && S.workspaces.some(function (w) { return w.id === session.workspace_id; })) {
        S.wsId = session.workspace_id;
        try { localStorage.setItem('ca.ws', S.wsId); } catch (e) { /* 忽略 */ }
        resetSearch(true);     // 搜索结果属于原来的文件夹
        renderWorkspace();
        loadSessions().then(null, report);
      }
      // 打开的对话属于另一个模式：总开关跟着对话走，地址改成那个模式的
      if (S.modes.length) {
        var sm = sessionMode(session);
        if (!session.mode) session.mode = sm;
        if (sm !== S.mode && findModeById(S.modes, sm)) applyMode(sm);
        var want = buildHash(sm, 'task/' + encodeURIComponent(sid));
        if (location.hash !== want && history.replaceState) history.replaceState(null, '', location.pathname + location.search + want);
      }
      var v = buildView(session, d.events, d.pending, d.artifacts, d.queue);
      // 开始计时不落账。以后端进程的实时快照为准，再重放请求期间收到的更新。
      if (d.compact_progress) {
        var progress = d.compact_progress;
        v.compactQueued = !!progress.queued;
        v.compacting = typeof progress.manual_since === 'number';
        v.compactSince = v.compacting ? progress.manual_since : null;
        v.autoCompactSince = v.status === 'running' && typeof progress.auto_since === 'number' ? progress.auto_since : null;
      } else if (S.view && S.view.sid === sid) {
        v.compacting = S.view.compacting;
        v.compactSince = S.view.compactSince;
        v.compactQueued = S.view.compactQueued;
        if (v.status === 'running') v.autoCompactSince = S.view.autoCompactSince;
      }
      // 版本 38：加载发出去以后用户改过范围的，以用户改的为准。这份回来的数据是改之前取的——
      // 不这样的话，刚打开对话就改范围，慢一步回来的这次加载会把界面上的范围盖回旧的，界面和后端就对不上了。
      if ((S.scopeEdits || 0) !== scopeEdits && S.view && S.view.sid === sid) {
        v.libraries = S.view.libraries; v.docs = S.view.docs; v.tags = S.view.tags;
      }
      var buf = S.buffer;
      S.buffer = [];
      S.loading = false;
      buf.forEach(function (ev) { reduceEvent(v, ev); });
      v.sid = sid;
      S.view = v;
      S.rendered = {};
      S.tlLive = null;
      S.rightSig = null;
      S.bannerSig = null;
      clear($('timeline'));
      for (var i = 0; i < S.sessions.length; i++) {
        if (S.sessions[i].id === sid) {
          S.sessions[i].status = v.status;
          S.sessions[i].turn_seq = v.turnSeq;
          S.sessions[i].stopping = !!session.stopping && !openHumanCheck(v);
          if (v.title) S.sessions[i].title = v.title;
        }
      }
      renderTaskList();
      renderTask({ scrollEnd: scrollEnd !== false, focusAttention: true });
      // 接管时旧线程也在退出。原卡已经生效，普通发言可以立即排队，不启动方块的停机等待。
      if (session.stopping && !openHumanCheck(v) && !S.stopping[sid]) stopTask('composer', true).catch(report);
      showResumePick(v);
    }, function (e) {
      if (S.sid !== sid || S.taskLoad !== ticket) return;
      S.loading = false;
      if (e && e.status === 404) { toast('这个对话已经不存在了。'); go('#/new'); return; }
      throw e;
    });
  }

  function dismissResumeTip() {
    var pick = SL.resumePick;
    if (pick && pick.dismiss) {
      pick.dismiss();
      pick.dismiss = null;
    }
  }

  function showResumePick(v) {
    var pick = SL.resumePick;
    if (!pick || pick.sid !== v.sid || (!pick.focus && !pick.reveal)) return;
    if (pick.focus) {
      pick.focus = false;
      var field = slashInput('composer');
      if (field) field.focus();
    }
    if (!pick.handoffSeq) {
      if (canResume(v.status, v.queue.length)) toast('已找回任务，输入“继续”接着做。', 'info', null, pick);
      else toast('任务状态已更新。', 'info');
      return;
    }
    var q = pickedHandoff(v, pick);
    if (!q) {
      if (pick.reveal) SL.resumePick = null;
      toast('刚才找回的网页接手已结束，请查看任务的最新状态。', 'info');
    } else if (q.detached) {
      var card = document.querySelector('#timeline .hc-card');
      if (card && card.scrollIntoView) card.scrollIntoView({ block: 'center' });
      toast('已找回原接手卡。程序重启后原网页连接已断开，请在这张卡上决定是否交还。', 'info');
    } else if (pick.reveal) {
      setWebOpen(true, true);
      toast('请在任务网页里' + handoffWords(q).bar + '。完成后可点“我做完了，继续”交还网页。', 'info');
    } else {
      toast('已找回任务，' + handoffWords(q).wait + '。输入“继续”打开任务网页。', 'info');
    }
    pick.reveal = false;
  }

  function renderTask(opts) {
    opts = opts || {};
    var v = S.view;
    if (!v) return;
    var st = v.status || 'idle';

    if (!canResume(st, v.queue.length)) dismissResumeTip();
    setText($('task-title'), v.title || '新对话');
    var tag = $('task-status');
    if (tag) {
      var partial = st === 'done' && (v.fileGap || v.goalGap);
      tag.className = 'status st-' + st + (needsAttention(st) ? ' is-need' : '') + (partial ? ' has-file-gap' : '');
      tag.textContent = openHumanCheck(v) ? handoffWords(openHumanCheck(v)).wait
        : partial ? verificationText(v)
        : (st === 'running' && modelWaitText(v) || statusText(st)) +
          (st === 'paused' && v.reason && v.reason !== '用户暂停' ? '：' + v.reason : '');
      // 顶部栏只在运行中、等你处理、出错时挂状态；做完了、没开始就不占地方
      tag.hidden = !(partial || isActive(st) || needsAttention(st) || st === 'failed');
    }
    var hasWork = !!(v.todo && v.todo.length) || Object.keys(v.artifacts || {}).length > 0;
    var hasSrc = Object.keys(v.hits || {}).length > 0;
    var hasRight = hasWork || hasSrc || !!S.preview;
    var rt = $('btn-right-toggle');
    if (rt) {
      var rtName = hasSrc ? (hasWork ? '来源与成品' : '来源') : '计划与成品';
      setText(rt.querySelector('span') || rt, rtName);
      rt.setAttribute('aria-label', rtName);
      rt.hidden = !(hasRight || rightShown());
      rt.setAttribute('aria-expanded', rightShown() ? 'true' : 'false');
      rt.title = rightShown() ? '收起右边的' + rtName : hasSrc ? '在右边看回答引用的原文' : '在右边看计划和做出来的文件';
      var rp = $('rightpane');
      if (rp) rp.setAttribute('aria-label', rtName);
    }
    renderWebToggle();
    renderDeep();
    renderScopeChips('composer');

    renderBanner(v);

    var wrap = $('timeline-wrap');
    var atBottom = !wrap || (wrap.scrollHeight - wrap.scrollTop - wrap.clientHeight < 120);
    renderTimeline(v);
    if (wrap && (opts.scrollEnd || atBottom)) wrap.scrollTop = wrap.scrollHeight;
    if (opts.focusAttention) {
      var card = document.querySelector('#timeline .needs-you');
      if (card && card.scrollIntoView) card.scrollIntoView({ block: 'center' });
    }
    updateJump();

    var input = $('composer-input');
    if (input) {
      input.classList.toggle('busy-hint', isActive(st));
      input.placeholder = (openHumanCheck(v) ? '新消息会排队，交还请点原任务卡'
        : st === 'waiting_input' ? '直接回答，或点上面的选项'
        : isActive(st) ? busyHint(S.busyInput)
        : st === 'done' ? '还要做什么？接着说'
        : '接着说点什么') + '。@ 引用工作区文件，/ 查看指令';
    }
    renderQueue(v);
    renderHandoffBar(v);
    // 输入框上面多出"排着几条"那一栏时，对话区变矮了：刚才在最底下的，还贴着底（不然最后一行被它挡住）
    if (wrap && (opts.scrollEnd || atBottom)) wrap.scrollTop = wrap.scrollHeight;
    updateSendBtn('composer');
    renderRight();
    updateDocTitle();
  }

  /** 正在做的时候输入框里的提示：排队还是打断，跟着设置走。 */
  function busyHint(mode) {
    return mode === 'interrupt' ? '随时补充或改要求（会打断它）'
      : mode === 'steer' ? '接着说：不打断，它做完手上这一步就看到；要打断先点停止'
      : '接着说也行，会排在后面；要打断先点停止';
  }

  /** 输入框上面那一栏：排着还没处理的消息。每条可以"现在就说"（打断这一轮）、撤回到输入框、删掉。 */
  function renderQueue(v) {
    var box = $('composer-queue');
    if (!box) return;
    var q = (v && v.queue) || [];
    var exclusive = !!openHumanCheck(v);
    var stopping = !!S.stopping[v.sid];
    // 正在整理上下文时排着的：不是"上一轮没做完"，整理完会自己发（版本 26）
    var qst = v.compacting && !isActive(v.status || 'idle') ? 'compacting' : v.status;
    var turn = v.turnSeq || undefined;
    var sig = v.sid + '|' + turn + '|' + qst + '|' + exclusive + '|' + stopping + '|' + q.map(function (x) { return x.id + (x.steer ? '*' : ''); }).join(',') + '|' + Object.keys(S.busy).filter(function (k) { return /^q-/.test(k); }).join(',');
    if (box.getAttribute('data-sig') === sig) return;
    box.setAttribute('data-sig', sig);
    clear(box);
    box.hidden = !q.length;
    if (!q.length) return;
    var sid = v.sid, held = queueHeld(q.length, qst);
    function call(method, path, key) {
      S.busy[key] = true; markDirty('task');
      return api(method, '/api/sessions/' + encodeURIComponent(sid) + path, method === 'POST' ? { turn_seq: turn } : undefined).then(function (r) {
        delete S.busy[key];
        if (S.view && S.sid === sid && r && Array.isArray(r.items)) S.view.queue = normalizeQueue(r.items);
        markDirty('task');
        return r;
      }, function (e) {
        delete S.busy[key]; markDirty('task');
        // 刚好被处理掉了：不算错，照最新的画
        if (e && e.status === 404) return api('GET', '/api/sessions/' + encodeURIComponent(sid) + '/queue').then(function (r) {
          if (S.view && S.sid === sid && r) S.view.queue = normalizeQueue(r.items);
          markDirty('task');
        });
        throw e;
      });
    }
    var head = h('div', { class: 'queue-head' }, h('span', { class: 'queue-title', text: exclusive ?
      '排着 ' + q.length + ' 条，交还网页并完成当前工作后依次处理' : queueHead(q.length, qst) }));
    if (held && !stopping) {
      var paused = qst === 'paused';
      head.appendChild(h('button', { class: paused ? 'btn btn-sm' : 'btn btn-sm btn-primary', type: 'button',
        text: paused ? '先发队首' : '接着发', disabled: !!S.busy['q-send'],
        title: paused ? '跳过原任务，直接处理最早排队的消息' : '从最早的一条开始按序处理',
        on: { click: function () { return call('POST', '/queue/send', 'q-send'); } } }));
    }
    if (q.length > 1 || held) {
      head.appendChild(h('button', { class: 'btn btn-sm btn-ghost', type: 'button', text: '都不发了', disabled: !!S.busy['q-clear'],
        on: { click: function () { return call('DELETE', '/queue', 'q-clear'); } } }));
    }
    box.appendChild(head);
    var list = h('ol', { class: 'queue-list' });
    q.forEach(function (x, i) {
      var line = queueLine(x), busy = !!S.busy['q-' + x.id];
      var plain = !x.files.length && !x.images && !x.skill && !x.deep && !x.clipped;
      list.appendChild(h('li', { class: 'queue-item' },
        h('span', { class: 'queue-n', 'aria-hidden': 'true', text: String(i + 1) }),
        h('span', { class: 'queue-text', title: x.text, text: line.text }),
        line.extra ? h('span', { class: 'queue-extra', text: line.extra }) : null,
        !exclusive && x.steer ? h('span', { class: 'queue-extra queue-steer', text: '插话：它做完手上这一步就看到' }) : null,
        h('span', { class: 'queue-acts' },
          // 插话：不打断，等它做完手上这一步就递进去（只有文字的才行）；已经是插话的可以改回排队
          held || exclusive || stopping || !x.canSteer || !isActive(v.status) ? null : h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: x.steer ? '改回排队' : '插一句', disabled: busy,
            title: x.steer ? '还是等这一轮做完再处理' : '不打断它：等它做完手上这一步，就把这句话告诉它',
            on: { click: function () { return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/queue/' + encodeURIComponent(x.id) + '/steer', { on: !x.steer, turn_seq: turn }).then(function (r) {
              if (S.view && S.sid === sid && r && Array.isArray(r.items)) S.view.queue = normalizeQueue(r.items);
              markDirty('task');
            }); } } }),
          held || exclusive || stopping ? null : h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '现在就说', disabled: busy,
            title: '不等了：打断正在做的这一轮，马上按这一条来', on: { click: function () { return call('POST', '/queue/' + encodeURIComponent(x.id) + '/now', 'q-' + x.id); } } }),
          plain ? h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '撤回', disabled: busy,
            title: '拿回输入框里接着改', on: { click: function () {
              return call('DELETE', '/queue/' + encodeURIComponent(x.id), 'q-' + x.id).then(function (r) {
                var inp = $('composer-input');
                if (!inp || !r || !r.ok) return;
                inp.value = inp.value.trim() ? inp.value.replace(/\s+$/, '') + '\n' + x.text : x.text;
                autosize(inp); inp.focus(); updateSendBtn('composer');
              });
            } } }) : null,
          h('button', { class: 'btn btn-ghost btn-sm queue-x', type: 'button', disabled: busy, 'aria-label': '删掉这一条', title: '删掉这一条',
            on: { click: function () { return call('DELETE', '/queue/' + encodeURIComponent(x.id), 'q-' + x.id); } } }, icon('x', 14)))));
    });
    box.appendChild(list);
  }

  function renderBanner(v) {
    var b = $('task-banner');
    if (!b) return;
    var stopping = !!S.stopping[v.sid] && !openHumanCheck(v);
    var sig = v.sid + '|' + v.status + '|' + v.reason + '|' + stopping;
    if (sig === S.bannerSig) return;
    S.bannerSig = sig;
    clear(b);
    b.className = 'banner';
    var st = v.status;
    var msg = '', act = null, loud = false;
    // "正在整理"不再放在顶上这一条里：在对话区底部、"正在想…"的那个位置（版本 26）
    if (stopping) {
      msg = '正在停止，等待当前操作退出。已完成的步骤和排队消息会保留。';
    } else if (st === 'paused') {
      loud = true;
      if (v.reason === '程序重启') msg = '上次运行被中断。已完成的步骤都在下面，点继续接着做。';
      else if (v.reason === '用户暂停' || !v.reason) msg = '已暂停。点继续接着做，也可以先补充要求再继续。';
      else msg = '已暂停：' + v.reason + '。处理好之后点继续。';
      act = { label: '继续', run: function () { return control('resume'); } };
    } else if (st === 'failed') {
      loud = true;
      msg = '出错了' + (v.reason ? '：' + v.reason : '') + '。可以点重试，或者换个说法再发一次。';
      act = { label: '重试', run: function () { return control('resume'); } };
    } else if (st === 'cancelled') {
      msg = '已取消。发一句话可以接着做。';
    }
    if (!msg) { b.hidden = true; return; }
    if (loud) b.classList.add('banner-loud');
    b.appendChild(h('span', { class: 'banner-text', text: msg }));
    if (act) b.appendChild(h('button', { class: 'btn btn-primary btn-sm', type: 'button', text: act.label, on: { click: act.run } }));
    b.hidden = false;
  }

  function control(op) {
    if (!S.sid) return;
    var sid = S.sid;
    if (op === 'cancel' && !window.confirm('取消这个对话里正在做的事？已经做完的步骤和文件会保留。')) return;
    var seq0 = viewSeq(sid), pick = SL.resumePick;
    return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/control', { op: op }).then(function () {
      if (pick && pick.sid === sid && SL.resumePick === pick) {
        dismissResumeTip();
        SL.resumePick = null;
      }
      // 另一窗口可能已经恢复并完成任务，重复确认时服务端不会产生状态事件。
      if (op === 'resume' && S.sid === sid && !S.loading && viewSeq(sid) === seq0) {
        return reloadTask(false).then(function () {
          if (pick && S.sid === sid && S.view) toast('任务当前状态：' + statusText(S.view.status, S.view), 'info');
        }, report);
      }
    });
  }

  /* ---------- 时间线（按 key 增量更新） ---------- */

  function depOf(it, v) {
    if (it.kind === 'question') return v.status + (it.answered ? '1' : '0') + (S.busy[questionBusyKey(it)] ? 'b' : '') +
      (it.hc && openHumanCheck(v) === it ? 'h' : '') + (it.hc && WEB.open && webHere() ? 'w' : '');
    if (it.kind === 'tool') return (it.state === 'awaiting' ? v.status : '') + '|' + (S.open[it.key] ? '1' : '0') + (S.busy[it.actionId] ? 'b' : '');
    if (it.kind === 'memory') return it.logId != null && S.memUndo[str(it.logId)] ? JSON.stringify(S.memUndo[str(it.logId)]) : '';
    if (it.kind === 'suggest') return (S.busy['sg' + it.key] ? 'b' : '') + (S.suggestSent[it.key] ? 's' : '');
    if (it.kind === 'skill') return S.skillUndo[it.key] || '';
    if (it.kind === 'assistant') {
      // 出处标签要等检索结果；核对结果、反馈、反馈框后到
      var fu = it.seq ? FB.ui[it.seq] : null;
      return Object.keys(v.hits || {}).length + '|' + v.mode + '|' + (it.seq && v.grounding[it.seq] ? 'g' : '') +
        '|' + (it.seq && v.feedback[it.seq] ? v.feedback[it.seq].rating : '') + '|' + (fu ? (fu.open ? 'o' : '') + (fu.busy ? 'b' : '') : '') + (FB.missing ? 'x' : '');
    }
    return '';
  }

  function renderTimeline(v) {
    var tl = $('timeline');
    if (!tl) return;
    if (!v.items.length) {
      clear(tl);
      S.rendered = {};
      tl.appendChild(h('p', { class: 'tl-empty', text: S.loading ? '正在加载…' : '还没有消息。在下面说一件要做的事就开始。' }));
      return;
    }
    var empty = tl.querySelector('.tl-empty');
    if (empty) tl.removeChild(empty);
    var keep = {};
    var prev = null;
    // 版本 40：这个对话画过一次以后再出来的条目才进场；刚打开对话时的那一屏不动
    var live = S.tlLive === v.sid && !S.loading;
    // 一轮里的步骤收成一行，成品收成文件卡片；批准、提问卡片照常单独显示
    var entries = groupTimeline(v.items, v.status, v.reconnecting);
    var liveText = compactLiveText(v);
    if (liveText) {
      var lk = 'compact-live-' + (v.autoCompactSince != null ? 'auto' : v.compacting ? 's' : 'q');
      var since = v.autoCompactSince != null ? v.autoCompactSince : v.compacting ? v.compactSince : null;
      entries.push({ type: 'item', key: lk, item: { key: lk, kind: 'compact-live', text: liveText, since: since, v: 0 } });
    }
    entries.forEach(function (entry) {
      var key = entry.key;
      keep[key] = true;
      var rec = S.rendered[key];
      var ver, dep;
      if (entry.type === 'item') { ver = entry.item.v; dep = depOf(entry.item, v); }
      else if (entry.type === 'steps') { ver = 0; dep = stepsSig(entry, S.open); }
      else { ver = 0; dep = filesSig(entry.files); }
      if (!rec || rec.v !== ver || rec.dep !== dep) {
        var el;
        try {
          el = entry.type === 'item' ? renderItem(entry.item, v)
            : entry.type === 'steps' ? renderStepsGroup(entry) : renderFileCards(entry.files);
        } catch (e) {
          if (window.console) console.error(e);
          el = h('div', { class: 'note note-error', text: '这一条显示不出来：' + (e.message || e) });
        }
        // 重画前焦点在这一条里的某个按钮上，重画后放回同一个按钮（展开、收起步骤时不丢焦点）
        var fk = rec && document.activeElement && rec.el.contains(document.activeElement) && document.activeElement.getAttribute
          ? document.activeElement.getAttribute('data-fk') : null;
        if (rec && rec.el.parentNode === tl) tl.replaceChild(el, rec.el);
        var born = rec ? rec.born : (live ? Date.now() : 0);
        rec = S.rendered[key] = { el: el, v: ver, dep: dep, born: born };
        arrive(el, born, entry);
        if (fk) {
          var again = el.querySelector('[data-fk="' + fk.replace(/["\\]/g, '') + '"]');
          if (again) { try { again.focus({ preventScroll: true }); } catch (e2) { again.focus(); } }
        }
      }
      var want = prev ? prev.nextSibling : tl.firstChild;
      if (want !== rec.el) tl.insertBefore(rec.el, want);
      prev = rec.el;
    });
    Object.keys(S.rendered).forEach(function (k) {
      if (!keep[k]) {
        var r = S.rendered[k];
        if (r.el.parentNode === tl) tl.removeChild(r.el);
        delete S.rendered[k];
      }
    });
    if (!S.loading) S.tlLive = v.sid;
  }

  /** 计时的那几个字：还在做的每秒更新（tickLive 找 .live-time 改字），做完的写死。没有可写的返回 null。 */
  function timeSpan(cls, timing, done) {
    if (!timing) return null;
    if (timing.since != null) {
      var now = Date.now() / 1000;
      return h('span', { class: cls + ' live-time', 'data-since': String(timing.since), title: '已经用了多久',
        text: formatElapsed(Math.floor(Math.max(0, now - timing.since))) });
    }
    if (!(timing.secs >= 1)) return null;
    return h('span', { class: cls, title: '用时', text: (done ? '用了 ' : '') + formatElapsed(timing.secs) });
  }

  /** 每秒一次：把还在做的那几处用时改成最新的（不重画时间线）。 */
  function tickLive() {
    var list = document.querySelectorAll ? document.querySelectorAll('.live-time[data-since]') : [];
    if (!list.length) return;
    var now = Date.now() / 1000;
    for (var i = 0; i < list.length; i++) {
      var since = parseFloat(list[i].getAttribute('data-since'));
      if (isFinite(since)) list[i].textContent = formatElapsed(Math.floor(Math.max(0, now - since)));
    }
  }

  /** 一轮的进度，折成一行："正在：读取 报表.xlsx… 12 秒" / "做了 5 步，其中 1 步出错 · 用了 1 分 12 秒"。点开看每一步。 */
  function renderStepsGroup(entry) {
    var f = entry.fold || foldSteps(entry.steps, {});
    var has = entry.steps.length > 0;
    var open = has && !!S.open[entry.key];
    var box = h('div', { class: 'steps' + (open ? ' is-open' : '') + (f.running ? ' is-running' : '') + (f.failed ? ' has-error' : '') +
      (f.waiting && !f.running ? ' is-waiting' : '') + (has ? '' : ' is-empty') });
    var kids = [
      h('span', { class: 'steps-dot', 'aria-hidden': 'true' }),
      f.text ? h('span', { class: 'steps-text', text: f.text }) : null,
      f.note ? h('span', { class: 'steps-note', text: f.note }) : null,
      timeSpan('steps-time', f, !f.running),
      has ? h('span', { class: 'steps-chev', 'aria-hidden': 'true' }, icon('chevron', 14)) : null];
    // 没有步骤可看的时候（还在想、或者这一轮只是回了一句话）：只是一行字，不能点
    if (!has) {
      box.appendChild(h('div', { class: 'steps-line', role: 'status' }, kids));
      return box;
    }
    box.appendChild(h('button', { class: 'steps-line', type: 'button', 'data-fk': 'g', 'aria-expanded': open ? 'true' : 'false',
      title: open ? '收起' : '展开看每一步',
      on: { click: function () { toggleSteps(entry.key, box); } } }, kids));
    if (f.scans && f.scans.length) {
      var list = h('div', { class: 'scan-progress', role: 'group', 'aria-label': '逐页笔记' });
      f.scans.forEach(function (r) {
        var name = fileName(r.path);
        list.appendChild(h('div', { class: 'scan-row', title: '原件共 ' + r.total + ' 页。这里只统计已保存的逐页笔记，最终核对结果见答复。' },
          h('span', { class: 'scan-name', text: name, title: r.path }),
          h('span', { class: 'scan-count', text: r.label }),
          r.prefix ? h('progress', { class: 'scan-meter', max: r.total, value: r.count, 'aria-label': name + ' 已有连续笔记的页数' }) : null));
      });
      if (f.scans.some(function (r) { return !r.prefix; })) {
        list.appendChild(h('div', { class: 'scan-count', text: '这里只显示逐页笔记，常规阅读的页数不计入。' }));
      }
      box.appendChild(list);
    }
    if (open) {
      var body = h('div', { class: 'steps-body' });
      entry.steps.forEach(function (it) { body.appendChild(renderStep(it)); });
      box.appendChild(body);
      if (S.stepsOpened === entry.key) { S.stepsOpened = null; expandIn(body); }
    }
    return box;
  }

  /** 这一轮做出来的文件：跟在回答下面，点了在右边预览，旁边可以下载。 */
  function renderFileCards(files) {
    var box = h('div', { class: 'file-cards' });
    files.forEach(function (f) {
      var name = fileName(f.path);
      box.appendChild(h('div', { class: 'file-card' },
        h('button', { class: 'fc-open', type: 'button', 'data-fk': 'o' + f.path, title: '预览 ' + f.path,
          on: { click: function () { return openPreview(f.path, f.version); } } },
          h('span', { class: 'fc-icon', 'aria-hidden': 'true' }, icon(IC_FILE, 16)),
          h('span', { class: 'fc-text' },
            h('span', { class: 'fc-name', text: name }),
            h('span', { class: 'fc-meta' },
              h('span', { class: 'mono', text: f.path }),
              f.version ? h('span', { class: 'ver mono', text: 'v' + f.version }) : null))),
        fileOpenSys(f.path, 'fc-sys', '打开'),
        fileDownload(f.path, f.version, 'fc-dl', icon('download', 16))));
    });
    return box;
  }

  function rerender() {
    if (!S.view) return;
    renderTimeline(S.view);
    updateJump();
  }

  function renderItem(it, v) {
    switch (it.kind) {
      case 'user': return renderUser(it);
      case 'assistant': return renderAssistant(it, v);
      case 'tool': return it.state === 'awaiting' ? renderApproval(it, v) : renderStep(it);
      case 'question': return renderQuestion(it, v);
      case 'artifact': return renderArtifactLine(it);
      case 'summary_held':
      case 'summary': return renderSummary(it);
      case 'compact-live': return renderCompactLive(it);
      case 'memory': return renderMemoryNote(it);
      case 'skill': return renderSkillNote(it);
      case 'suggest': return renderSuggest(it);
      case 'note': return h('div', { class: 'note note-' + (it.tone || 'notice'), role: it.tone === 'error' ? 'alert' : it.tone === 'coverage' ? 'status' : null },
        h('span', { class: 'note-mark', 'aria-hidden': 'true' }, icon(it.tone === 'error' || it.tone === 'coverage' ? 'alert' : it.tone === 'memory' ? 'memory' : 'info', 12)),
        h('span', { class: 'note-text', text: it.text }));
      default: return h('div', { hidden: true });
    }
  }

  function renderUser(it) {
    var box = h('div', { class: 'msg msg-user' });
    var bubble = h('div', { class: 'bubble' });
    // 技能和附件挂在气泡下面一行，气泡里只放说的话和图片
    var meta = h('div', { class: 'user-meta' });
    if (it.steer) meta.appendChild(h('span', { class: 'skill-tag steer-tag', title: '它做事的过程中你插的一句：没有打断，它做完手上那一步就看到了', text: '插话' }));
    if (it.deep) meta.appendChild(h('span', { class: 'skill-tag deep-tag', title: '这一条开了深入研究' }, icon('search', 13), h('span', { text: '深入研究' })));
    if (it.skill) meta.appendChild(h('span', { class: 'skill-tag', title: '点名要用这个技能' }, icon('skill', 13), h('span', { text: '技能：' + it.skill })));
    if (it.text) bubble.appendChild(h('div', { class: 'user-text', text: it.text }));
    var imgs = (it.images || []).filter(function (u) { return typeof u === 'string' && /^data:image\/(png|jpe?g|gif|webp|bmp);base64,/i.test(u); });
    if (imgs.length) {
      var row = h('div', { class: 'user-images' });
      imgs.forEach(function (u) { row.appendChild(h('img', { src: u, alt: '附带的图片', loading: 'lazy' })); });
      bubble.appendChild(row);
    }
    var files = it.files || [];
    if (files.length) {
      var fr = h('div', { class: 'user-files' });
      files.forEach(function (f) {
        fr.appendChild(h('button', { class: 'att att-sent', type: 'button', title: '预览 ' + f.path,
          on: { click: function () { return openPreview(f.path); } } },
          h('span', { class: 'att-icon', 'aria-hidden': 'true' }, icon(IC_FILE, 14)),
          h('span', { class: 'att-text' }, h('span', { class: 'att-name', text: f.name }),
            h('span', { class: 'att-meta', text: [f.path.indexOf('/') >= 0 ? f.path.slice(0, f.path.lastIndexOf('/')) : '工作区',
              f.size != null ? formatSize(f.size) : ''].filter(Boolean).join(' · ') }))));
      });
      meta.appendChild(fr);
    }
    if (bubble.firstChild) box.appendChild(bubble);
    if (meta.firstChild) box.appendChild(meta);
    // 版本 21：从这句话分出一个新对话（改一改再发，或者原样重来）。原来的对话不动
    if (it.seq != null && it.text && S.sid) {
      var edit = h('button', { class: 'msg-act', type: 'button', title: '分出一个新对话：这句话之前的内容都带过去，这句话放进输入框里让你改。原来的对话不动',
        text: '改一改重发' });
      edit.addEventListener('click', guard(function () { return forkFrom(S.sid, it.seq, false); }));
      var again = h('button', { class: 'msg-act', type: 'button', title: '分出一个新对话，把这句话原样再发一遍。原来的对话不动', text: '重来' });
      again.addEventListener('click', guard(function () { return forkFrom(S.sid, it.seq, true); }));
      box.appendChild(h('div', { class: 'msg-acts' }, edit, again));
    }
    return box;
  }

  /** 从某一句话分出新对话（POST /api/sessions/<id>/fork）。resend：在新对话里把那句话原样再发；否则放进输入框等用户改。 */
  function forkFrom(sid, seq, resend) {
    var body = { resend: !!resend };
    if (typeof seq === 'number') body.seq = seq;
    return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/fork', body).then(function (r) {
      var s = r && r.session;
      if (!s || !s.id) throw new Error('没有分出来。');
      if (!r.resent) S.prefill = { sid: s.id, text: str(r.text) };
      return loadSessions().then(null, function () {}).then(function () {
        go('#/task/' + encodeURIComponent(s.id));
        toast(forkToast(r), 'info');
      });
    });
  }

  function renderAssistant(it, v) {
    v = v || S.view || { hits: {}, grounding: {}, feedback: {} };
    var box = h('div', { class: 'msg msg-agent' + (it.streaming ? ' is-streaming' : '') });
    var md = h('div', { class: 'md' });
    setMarkdown(md, it.text);
    decorateMarkdown(md);
    var g = it.seq && v.grounding ? v.grounding[it.seq] : null;
    // 出处标签：在渲染好的 DOM 上换文字节点（不另写 innerHTML）
    if (!it.streaming) decorateCites(md, v, g);
    box.appendChild(md);
    if (!it.streaming && str(it.text).trim()) {
      var hs = v.mode === 'hspace';
      var final = !it.calls;          // 带工具调用的是中间的话（"我先查一下"），不写依据
      var hits = v.hits || {};
      var nums = citedNums(it.text, function (n) { return !!hits[n]; });
      if (final && (hs || nums.length || g)) {
        var parts = basisParts(nums.length, hs ? 'hspace' : '', g);
        if (parts.length) box.appendChild(basisLine(parts, nums));
      }
      // 写完的回答下面：复制（悬停或聚焦时出现）；Hspace 的回答还有赞、踩，点过的常显
      var fb = hs && final ? feedbackButtons(v, it) : null;
      var rated = fb && it.seq && v.feedback[it.seq] && v.feedback[it.seq].rating;
      if (hs && final) { var fbx = feedbackBox(v, it); if (fbx) box.appendChild(fbx); }
      box.appendChild(h('div', { class: 'msg-actions' + (rated ? ' has-rating' : '') },
        copyButton('msg-act', function () { return stripThink(str(it.text)).trim(); }, '复制这条回答'), fb));
    }
    return box;
  }

  /** 复制按钮：点了把 get() 的文字放进剪贴板，按钮上短暂显示"已复制"。 */
  function copyButton(cls, get, label) {
    var txt = h('span', { text: '复制' });
    var b = h('button', { class: cls, type: 'button', title: label, 'aria-label': label }, icon('copy', 14), txt);
    b.addEventListener('click', guard(function () {
      return copyText(get()).then(function () {
        b.classList.add('is-done');
        txt.textContent = '已复制';
        setTimeout(function () { b.classList.remove('is-done'); txt.textContent = '复制'; }, 1600);
      }, function () { toast('没能复制。可以手动选中文字再复制。'); });
    }));
    return b;
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext !== false) {
      return navigator.clipboard.writeText(text).then(null, function () { return copyFallback(text); });
    }
    return copyFallback(text);
  }

  function copyFallback(text) {
    return new Promise(function (resolve, reject) {
      var ta = h('textarea', { class: 'sr-only', readonly: true, 'aria-hidden': 'true' });
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      if (ok) resolve(); else reject(new Error('copy'));
    });
  }

  var NUM_CELL = /^[\s(（]*[-+−–]?[¥$€£]?\s*\d[\d,，]*(\.\d+)?\s*(%|％|万|亿|元|万元|亿元|倍|个|人|天|次|页|件|k|K|M)?[)）]?\s*$/;

  /** 渲染好的 Markdown 上再加两样（都用 DOM 接口）：代码块右上角的"复制"，表格里数字列右对齐。 */
  function decorateMarkdown(md) {
    var pres = md.querySelectorAll('pre.md-code');
    for (var i = 0; i < pres.length; i++) {
      (function (pre) {
        var code = pre.querySelector('code') || pre;
        pre.appendChild(copyButton('code-copy', function () { return code.textContent; }, '复制这段代码'));
      })(pres[i]);
    }
    var tables = md.querySelectorAll('table');
    for (var t = 0; t < tables.length; t++) {
      var rows = tables[t].rows, cols = {};
      for (var r = 0; r < rows.length; r++) {
        for (var c = 0; c < rows[r].cells.length; c++) {
          var cell = rows[r].cells[c];
          if (cell.tagName !== 'TD') continue;
          var v = cell.textContent.trim();
          if (!v || v === '-' || v === '—') continue;
          if (!cols[c]) cols[c] = { num: 0, all: 0 };
          cols[c].all++;
          if (NUM_CELL.test(v)) cols[c].num++;
        }
      }
      for (var r2 = 0; r2 < rows.length; r2++) {
        for (var c2 = 0; c2 < rows[r2].cells.length; c2++) {
          var k = cols[c2];
          if (k && k.all && k.num === k.all) rows[r2].cells[c2].classList.add('num');
        }
      }
    }
  }

  var STEP_STATE = {
    planned: '准备中', approved: '已批准', running: '进行中', done: '', failed: '没成功',
    voided: '未执行：你改了要求', denied: '你拒绝了', unknown: '结果未知', awaiting: '等你批准'
  };

  function stepMark(state) {
    var cls = 'step-mark sm-' + state;
    if (state === 'done') return h('span', { class: cls, 'aria-hidden': 'true' }, svgCheck());
    if (state === 'failed' || state === 'denied') return h('span', { class: cls, 'aria-hidden': 'true', text: '×' });
    if (state === 'unknown') return h('span', { class: cls, 'aria-hidden': 'true', text: '?' });
    if (state === 'voided') return h('span', { class: cls, 'aria-hidden': 'true', text: '–' });
    return h('span', { class: cls, 'aria-hidden': 'true' });
  }

  function svgCheck() {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 12 12');
    svg.setAttribute('width', '10');
    svg.setAttribute('height', '10');
    var p = document.createElementNS(ns, 'path');
    p.setAttribute('d', 'M2.5 6.2l2.3 2.3 4.7-5');
    p.setAttribute('fill', 'none');
    p.setAttribute('stroke', 'currentColor');
    p.setAttribute('stroke-width', '1.6');
    svg.appendChild(p);
    return svg;
  }

  function renderStep(it) {
    var info = stepText(it);
    if (info.hidden && it.state !== 'failed') return h('div', { class: 'step-hidden', hidden: true });
    var disp = displayOf(it.display);
    var open = !!S.open[it.key];
    var box = h('div', { class: 'step st-' + it.state + (open ? ' is-open' : '') + (it.looped ? ' is-looped' : '') + (it.tool === 'tool_load' ? ' is-load' : '') });
    var line = h('button', { class: 'step-line', type: 'button', 'data-fk': 's' + it.key, 'aria-expanded': open ? 'true' : 'false',
      title: open ? '收起' : '展开看详细参数和结果',
      on: { click: function () { S.open[it.key] = !S.open[it.key]; rerender(); } } },
      stepMark(it.looped ? 'voided' : it.state),
      info.icon ? h('span', { class: 'step-kind', 'aria-hidden': 'true' }, icon(info.icon, 14)) : null,
      h('span', { class: 'step-verb' + (disp ? ' is-display' : ''), text: info.verb }),
      info.target ? h('span', { class: 'step-target mono', text: info.target }) : null,
      it.hits ? h('span', { class: 'step-target', text: it.hits.length ? '找到 ' + it.hits.length + ' 条' : '没找到' }) : null,
      // 第 3.8 节：重复的调用被程序拦下了
      it.looped ? h('span', { class: 'step-state step-loop', title: '同样的调用连续 ' + it.looped + ' 次结果都一样，这一次没有执行，让它换个做法',
        text: '重复的调用，已拦下' })
        : it.unasked ? h('span', { class: 'step-state', title: '全放行下不弹确认：删你的文件、直接改原件、提交这几种，你的话里说了才做', text: '没做：你没让做' })
        : STEP_STATE[it.state] ? h('span', { class: 'step-state', text: STEP_STATE[it.state] }) : null,
      it.looped ? null : timeSpan('step-time', stepTiming(it), false),
      h('span', { class: 'step-chev', 'aria-hidden': 'true' }));
    box.appendChild(line);
    if ((it.state === 'failed' || it.state === 'unknown') && it.result && !open && !it.looped) {
      box.appendChild(h('div', { class: 'step-why', text: clip(it.result, 160) }));
    }
    if (open) {
      var body = h('div', { class: 'step-body' });
      var facts = disp ? displayFacts(disp) : null;
      if (facts && facts.children.length) body.appendChild(facts);
      if (it.hits && it.hits.length) {
        body.appendChild(h('div', { class: 'kv-caption', text: '找到的片段' }));
        body.appendChild(kbHitList(it.hits));
      }
      body.appendChild(h('div', { class: 'kv-caption', text: '参数' }));
      body.appendChild(h('pre', { class: 'raw mono', text: prettyArgs(it) }));
      if (it.parseError) body.appendChild(h('p', { class: 'step-why', text: '参数有问题：' + it.parseError }));
      if (it.result != null) {
        body.appendChild(h('div', { class: 'kv-caption', text: '结果' }));
        body.appendChild(h('pre', { class: 'raw mono', text: prettyResult(it.result) }));
        if (it.truncated) body.appendChild(h('p', { class: 'muted small', text: '结果很长，这里只显示了一部分；完整内容已存到文件夹的 .agent 目录里。' }));
      } else if (it.state === 'running') {
        body.appendChild(h('p', { class: 'muted small', text: '还在执行…' }));
      }
      body.appendChild(h('p', { class: 'muted small mono', text: it.tool + (it.actionId ? '  ' + it.actionId : '') }));
      box.appendChild(body);
    }
    return box;
  }

  /** 浏览器 / 桌面步骤展开后：页面标题、网站（或程序）、要填的文字。 */
  function displayFacts(d) {
    var dl = h('dl', { class: 'step-facts' });
    var isWeb = d.kind === 'browser';
    if (d.page) append(dl, [h('dt', { text: isWeb ? '页面' : '窗口' }), h('dd', { text: d.page })]);
    if (d.host) append(dl, [h('dt', { text: isWeb ? '网站' : '程序' }), h('dd', { class: 'mono', text: d.host })]);
    if (d.text) append(dl, [h('dt', { text: '填的文字' }), h('dd', { class: 'fill-text', text: d.text })]);
    return dl;
  }

  function prettyArgs(it) {
    if (it.args && Object.keys(it.args).length) {
      try { return JSON.stringify(it.args, null, 2); } catch (e) { /* 继续往下 */ }
    }
    return str(it.rawArgs) || '（没有参数）';
  }

  var ARG_LABEL = {
    path: '文件', content: '内容', old: '原来的文字', new: '改成', src: '原位置', dst: '新位置', code: '代码',
    markdown: '正文', query: '关键词', url: '网址', sheets: '工作表', slides: '幻灯片', title: '标题', subtitle: '副标题',
    text: '内容', when: '时间', prompt: '要做的事', task: '调查内容', path_a: '表 A', path_b: '表 B', sheet_a: '表 A 工作表',
    sheet_b: '表 B 工作表', key_a: '表 A 主键', key_b: '表 B 主键', compare: '比较的列', output_path: '结果存到', name: '名称',
    glob: '文件名规则', scope: '范围', items: '清单', question: '问题', options: '选项',
    action: '做法', target: '记在哪', old_text: '原来那条', description: '描述', body: '正文', session_id: '对话', around: '位置'
  };

  /** 浏览器 / 桌面动作的批准卡片：一句话的动作、页面标题和网站、要填的文字。参数收在"细节"里。 */
  function renderDisplayApproval(it, v, d) {
    var isDelete = it.risk === 'delete' || it.risk === 'pay', isSubmit = it.risk === 'submit' || it.risk === 'own_submit';
    var card = h('section', { class: 'approve needs-you' + (isDelete ? ' is-delete' : isSubmit ? ' is-submit' : ''),
      'aria-label': '需要你批准：' + d.title });
    card.appendChild(h('header', { class: 'approve-head' },
      h('span', { class: 'approve-kind', 'aria-hidden': 'true' }, icon(d.kind === 'desktop' ? 'monitor' : 'globe', 16)),
      h('span', { class: 'approve-title', text: d.title }),
      isDelete || isSubmit ? h('span', { class: 'risk risk-' + (it.risk === 'own_submit' ? 'submit' : it.risk === 'pay' ? 'delete' : it.risk), text: riskLabel(it.risk) }) : null,
      h('span', { class: 'need-tag', text: '等你批准' })));
    if (d.page || d.host) {
      card.appendChild(h('p', { class: 'approve-where' },
        d.page ? h('span', { class: 'approve-page', text: d.page }) : null,
        d.host ? h('span', { class: 'approve-host mono', text: d.host }) : null));
    }
    if (d.text) {
      card.appendChild(h('div', { class: 'approve-fill' },
        h('span', { class: 'arg-k', text: '要填的文字' }), h('span', { class: 'arg-v', text: d.text })));
    }
    var note = {
      'delete': '这一步会在网页上删除，做了可能撤不回来。',
      pay: '这一步会在网页上付款、转账、下单或注销账号，做了撤不回来。看清金额和对方再批准。全放行下这一种也会先问你。',
      submit: '提交以后可能撤不回来。先在网页面板里看一眼填的内容。',
      // 版本 30：用你自己的 Chrome 时，提交用的是你登录着的账号；每步都问、自动下都问，没有"以后都允许"（全放行不弹卡，见版本 39）
      own_submit: '会用你在 Chrome 里登录着的账号提交，提交以后可能撤不回来。先到 Chrome 里「助手」那组标签页看一眼填的内容。',
      external: it.tool === 'browser_open' ? '这个网站不在允许的名单里。' : '会访问公司外部的网络或系统。',
      native_input: '将操作当前桌面窗口。请确认程序、控件和内容，尤其是提交、删除和保存。',
      original: '会直接修改你的原文件。仅批准这一次，修改前会保留旧版本。',
      exec: '会操作这台电脑上的程序。'
    }[it.risk];
    if (note) card.appendChild(h('p', { class: 'approve-note', text: note }));
    if (it.hook) card.appendChild(h('p', { class: 'approve-note approve-hook', text: hookNote(it.hook) }));
    var raw = prettyArgs(it);
    if (it.args && Object.keys(it.args).length) {
      card.appendChild(h('div', { class: 'approve-args' }, h('details', { class: 'arg-long' },
        h('summary', {}, h('span', { text: '细节' }), h('span', { class: 'muted small', text: '（' + it.tool + ' 的参数）' })),
        h('pre', { class: 'raw mono', text: raw }))));
    }
    card.appendChild(approveActions(it, v, isDelete));
    return card;
  }

  /** 批准卡片底下的按钮：批准、拒绝、（能给时）以后都允许。 */
  function approveActions(it, v, isDelete) {
    var busy = !!S.busy[it.actionId];
    var off = busy || !it.actionId;
    var actions = h('div', { class: 'approve-actions' });
    var web = !!displayOf(it.display);
    var byKey = !off && soleApproval(v, S.busy) === it;         // 版本 40：只有这一步在等、不是删除付款时，Ctrl + Enter 也能批准
    actions.appendChild(h('button', { class: 'btn ' + (isDelete ? 'btn-danger' : 'btn-primary'), type: 'button', disabled: off,
      title: byKey ? '也可以按 ' + (/Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘' : 'Ctrl') + ' + Enter（输入框空着时）' : null,
      on: { click: function () { return decide(it, true, false); } } },
      isDelete && !web ? '批准删除' : '批准',
      byKey ? h('span', { class: 'key-hint', 'aria-hidden': 'true' }, h('kbd', { text: /Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘ ⏎' : 'Ctrl ⏎' })) : null));
    actions.appendChild(h('button', { class: 'btn', type: 'button', disabled: off, text: '拒绝',
      on: { click: function () { return decide(it, false, false); } } }));
    var always = alwaysOption(it);
    if (always) {
      actions.appendChild(h('button', { class: 'btn btn-ghost', type: 'button', disabled: off,
        text: always.label, title: always.title || ('以后「' + toolInfo(it.tool, it.args, it.risk).verb + '」不再询问，可以在设置里改回来'),
        on: { click: function () { return decide(it, true, true); } } }));
    }
    if (v.status === 'paused') actions.appendChild(h('span', { class: 'muted small', text: '对话已暂停。批准后点「继续」才会执行。' }));
    return actions;
  }

  /** 安装技能的批准卡片：从哪儿装、装哪几个、检查出来什么。检查没过的那几个划掉，同意了也不会装。 */
  function renderSkillInstallApproval(it, v, d) {
    var card = h('section', { class: 'approve needs-you', 'aria-label': '需要你批准：' + d.title });
    card.appendChild(h('header', { class: 'approve-head' },
      h('span', { class: 'approve-title', text: d.title }), h('span', { class: 'need-tag', text: '等你批准' })));
    card.appendChild(h('p', { class: 'approve-target', text: '来源：' + (d.source || '（没写）') }));
    card.appendChild(h('p', { class: 'approve-note', text: '技能是别人写的做事方法。装上以后，遇到相关的事我会照它做。不想要了可以在技能页删掉。' }));
    if (d.items.length) {
      var ul = h('ul', { class: 'skill-pick' });
      d.items.forEach(function (x) {
        var li = h('li', { class: 'skill-pick-row' + (x.installable ? '' : ' is-off') },
          h('div', { class: 'skill-pick-head' }, h('span', { class: 'mono', text: x.name }),
            !x.installable ? h('span', { class: 'tag tag-bad', text: '不装' }) : x.verdict === 'warn' ? h('span', { class: 'tag tag-warn', text: '留意' }) : null,
            x.stateText ? h('span', { class: 'muted small', text: x.stateText }) : null),
          x.description ? h('div', { class: 'row-text', text: x.description }) : null);
        x.findings.forEach(function (f) {
          li.appendChild(h('div', { class: 'skill-find is-' + f.level, text: (f.level === 'block' ? '检查没过：' : f.level === 'warn' ? '留意：' : '') + f.text }));
        });
        ul.appendChild(li);
      });
      card.appendChild(ul);
    }
    d.notes.forEach(function (n) { card.appendChild(h('p', { class: 'approve-note', text: n })); });
    if (it.hook) card.appendChild(h('p', { class: 'approve-note approve-hook', text: hookNote(it.hook) }));
    card.appendChild(approveActions(it, v, false));
    return card;
  }

  function renderApproval(it, v) {
    var inst = it.tool === 'skill_install' ? skillInstallOf(it.display) : null;
    if (inst && inst.step === 'install') return renderSkillInstallApproval(it, v, inst);
    var disp = displayOf(it.display);
    if (disp) return renderDisplayApproval(it, v, disp);
    var info = toolInfo(it.tool, it.args, it.risk);
    var isDelete = it.risk === 'delete';
    var args = it.args || {};
    var isSkill = it.tool === 'skill_save';
    var card = h('section', { class: 'approve needs-you' + (isDelete ? ' is-delete' : ''), 'aria-label': '需要你批准：' + info.verb });
    // 一句话说它想做什么；右边"等你批准"；下面是对象（路径、文件名）和一句说明
    card.appendChild(h('header', { class: 'approve-head' },
      h('span', { class: 'approve-title', text: isSkill ? '存成技能' : info.verb }),
      h('span', { class: 'need-tag', text: '等你批准' })));
    if (isSkill) {
      card.appendChild(h('p', { class: 'approve-target', text: str(args.name) || '（没有填名字）' }));
      if (args.description) card.appendChild(h('p', { class: 'approve-note', text: str(args.description) }));
      card.appendChild(h('p', { class: 'approve-note', text: '保存后，以后遇到同类的事，Agent 会照这个做法做。不想要了可以在技能页删除。' }));
    } else if (info.target) card.appendChild(h('p', { class: 'approve-target', text: info.target }));
    var note = isSkill ? '' : {
      'delete': '文件会先移到文件夹里的回收目录（.agent/trash），需要时可以找回。',
      overwrite: fileApprovalNote(it),
      original: fileApprovalNote(it),
      exec: '会在这台电脑上运行一段代码，最长 2 分钟。',
      external: '会访问公司外部的网络或系统。',
      read_outside: '要读的文件不在当前文件夹里，只读不改。想以后都直接读，把批准方式改成「全放行」。',
      write_outside: '要把做好的文件另存一份到当前文件夹外面，原件不动。想以后都直接存，把批准方式改成「全放行」。'
    }[it.risk];
    if (note) card.appendChild(h('p', { class: 'approve-note', text: note }));
    if (it.hook) card.appendChild(h('p', { class: 'approve-note approve-hook', text: hookNote(it.hook) }));

    // 参数：短的直接列出，长的折叠。保存技能时只把正文放在一个可以滚动的等宽文本块里
    var details = h('div', { class: 'approve-args' });
    if (isSkill) {
      var skillBody = str(args.body);
      details.appendChild(h('div', { class: 'kv-caption', text: '正文' + (skillBody ? '（' + skillBody.length + ' 字）' : '') }));
      details.appendChild(h('pre', { class: 'raw mono skill-pre', tabindex: '0', 'aria-label': '技能正文', text: skillBody || '（没有正文）' }));
    }
    if (!isSkill) Object.keys(args).forEach(function (k) {
      var val = args[k];
      var text = typeof val === 'string' ? val : prettyResult(str(val));
      var label = ARG_LABEL[k] || k;
      if (text.length > 120 || text.indexOf('\n') >= 0) {
        details.appendChild(h('details', { class: 'arg-long' },
          h('summary', {}, h('span', { text: label }), h('span', { class: 'muted small', text: '（' + text.length + ' 字，点开查看）' })),
          h('pre', { class: 'raw mono', text: text })));
      } else if (!(text && info.target && info.target.indexOf(text) >= 0)) {
        details.appendChild(h('div', { class: 'arg-short' },
          h('span', { class: 'arg-k', text: label }), h('span', { class: 'arg-v mono', text: text })));
      }
    });
    if (details.children.length) card.appendChild(details);
    // 保存技能会影响以后所有同类任务，每次都单独问，不给"以后都允许"（alwaysOption 里判断）
    card.appendChild(approveActions(it, v, isDelete));
    return card;
  }

  function decide(it, allow, always) {
    if (!it.actionId) return;
    var aid = it.actionId;
    S.busy[aid] = true;
    rerender();
    return api('POST', '/api/actions/' + encodeURIComponent(aid) + '/decide', { allow: !!allow, always: !!always }).then(function () {
      delete S.busy[aid];
      setTimeout(function () { focusComposer(); }, 60);     // 卡片收走以后光标落空：放回输入框
      if (it.state === 'awaiting') { it.state = allow ? 'approved' : 'denied'; touch(it); }
      if (allow && always && (it.tool === 'browser_open' || it.tool === 'web_fetch')) {
        var d = displayOf(it.display);
        var hm = /^https?:\/\/([^\/?#:]+)/i.exec(str(parseArgs(it.args).url));
        var site = d && d.host ? d.host : (hm ? hm[1].toLowerCase() : '');
        toast(site ? '以后打开或读 ' + site + ' 不再询问。' : '以后打开这个网站不再询问。', 'info');
      }
      markDirty('task');
    }, function (e) {
      delete S.busy[aid];
      rerender();
      throw e;
    });
  }

  function renderQuestion(it, v) {
    if (it.hc) return renderHumanCheck(it, v);
    var live = !it.answered && v.status === 'waiting_input';
    var card = h('section', { class: 'ask' + (live ? ' needs-you' : ' is-done'), 'aria-label': '需要你回答' });
    if (live) card.appendChild(h('header', { class: 'approve-head' }, h('span', { class: 'approve-title', text: '问你一件事' }),
      h('span', { class: 'need-tag', text: '等你回答' })));
    card.appendChild(h('p', { class: 'ask-q', text: it.question }));
    if (live) {
      if (it.options && it.options.length) {
        var opts = h('div', { class: 'ask-options' });
        it.options.forEach(function (o) {
          opts.appendChild(h('button', { class: 'btn btn-option', type: 'button', text: o, disabled: !!S.busy['q' + it.key],
            on: { click: function () { return answer(it, o); } } }));
        });
        card.appendChild(opts);
      }
      card.appendChild(h('p', { class: 'muted small', text: '也可以直接在下面的输入框里回答。' }));
    } else if (it.answered) {
      card.appendChild(h('p', { class: 'ask-a' }, h('span', { class: 'muted', text: '你的回答：' }), h('span', { text: it.answer || '（已回答）' })));
    } else {
      card.appendChild(h('p', { class: 'muted small', text: '这个问题还没有回答。' }));
    }
    return card;
  }

  /** 员工持有网页，原提问的选项是唯一可以交还这次接管的入口。 */
  function renderHumanCheck(it, v) {
    var live = openHumanCheck(v) === it;
    if (!live) {
      return h('div', { class: 'note note-notice' },
        h('span', { class: 'note-mark', 'aria-hidden': 'true' }, icon(it.how === 'auto' ? 'check' : 'info', 12)),
        h('span', { class: 'note-text', text: humanCheckDone(it) }));
    }
    var card = h('section', { class: 'ask needs-you hc-card', 'aria-label': handoffWords(it).need });
    card.appendChild(h('header', { class: 'approve-head' },
      h('span', { class: 'approve-kind', 'aria-hidden': 'true' }, icon('globe', 16)),
      h('span', { class: 'approve-title', text: handoffWords(it).need }),
      h('span', { class: 'need-tag', text: '等你处理' })));
    card.appendChild(h('p', { class: 'ask-q', text: (it.host ? '「' + it.host + '」 ' : '') + (it.detached ?
      '程序已重启，原网页连接已断开。交还后，原网页上的操作会记为无法核实。' : (it.question || handoffWords(it).need)) }));
    card.appendChild(h('p', { class: 'approve-note', text: '网页由你独占。掉线后 Agent 也会等你。准备交还时，点“我做完了，继续”。' }));
    var acts = h('div', { class: 'ask-options' });
    var here = WEB.open && webHere() && WEB.sid === S.sid;
    if (!here && !it.detached) acts.appendChild(h('button', { class: 'btn btn-primary', type: 'button', text: '打开网页', on: { click: function () { setWebOpen(true, true); } } }));
    (it.options || []).forEach(function (o) {
      acts.appendChild(h('button', { class: 'btn btn-option', type: 'button', text: o, disabled: !!S.busy[questionBusyKey(it)],
        on: { click: function () { return answerHandoff(it, o); } } }));
    });
    card.appendChild(acts);
    return card;
  }

  function handoffWords(q) {
    var W = {
      check: { need: '需要你完成人机验证', wait: '等你完成人机验证', bar: '完成人机验证' },
      password: { need: '需要你自己输入密码', wait: '等你输入密码', bar: '输入密码并登录' },
      code: { need: '需要你自己输入验证码', wait: '等你输入验证码', bar: '输入验证码' },
      manual: { need: '你正在操作原网页', wait: '等你交还网页', bar: '完成操作' }
    };
    return W[q && q.what] || W.check;
  }

  function renderHandoffBar(v) {
    var bar = $('wp-handoff');
    if (!bar) return;
    var q = v && v.sid === WEB.sid ? openHumanCheck(v) : null;
    var sig = q ? questionBusyKey(q) + '|' + !!q.detached + '|' + !!S.busy[questionBusyKey(q)] + '|' + (WEB.state && WEB.state.view) :
      'take|' + (v && v.sid) + '|' + takeoverState(v, WEB) + '|' + !!(v && S.busy['take/' + v.sid]) + '|' + (v && WEB.acting[v.sid] ? 1 : 0);
    if (bar.getAttribute('data-sig') === sig) return;
    bar.setAttribute('data-sig', sig);
    clear(bar);
    bar.hidden = !q;
    document.body.classList.toggle('web-handoff', !!q);
    if (!q) { renderTakeover(v, bar); return; }
    bar.classList.remove('is-take');
    var win = WEB.state && WEB.state.view === 'window';
    bar.appendChild(h('span', { class: 'wp-handoff-text', text: q.detached ? '原网页连接已断开，Agent 仍在等你交还。' :
      (win ? '请在打开的浏览器窗口里' : '请在下面的网页里') + handoffWords(q).bar + '，完成后点按钮交还。' }));
    (q.options || []).forEach(function (o, i) {
      bar.appendChild(h('button', { class: 'btn btn-sm' + (i === 0 ? ' btn-primary' : ' btn-ghost'), type: 'button', text: o,
        disabled: !!S.busy[questionBusyKey(q)], on: { click: function () { return answerHandoff(q, o); } } }));
    });
  }

  /** 网页归属以服务端的原任务卡为准。 */
  function takeoverState(v, web) {
    if (!v || !web || v.sid !== web.sid || !web.state || !web.state.open) return '';
    return v.status === 'running' ? 'offer' : '';
  }

  /** 这一条在 Agent 开着网页干活时一直在：是"想接手可以点"，不是"请你接手"（2026-12-01 用户问"立马就要我手动接管吗"）。
   *  真要用户动手时出的是人工接管卡（"需要你自己……"）。 */
  function takeoverWords() {
    return { text: 'Agent 在操作这个网页，不用你动手。想自己来再点右边。', button: '我来操作',
             hint: '接手后这个网页只由你操作，Agent 等你交还' };
  }

  function renderTakeover(v, bar) {
    var st = takeoverState(v, WEB);
    bar.hidden = !st;
    bar.classList.toggle('is-take', !!st);
    if (!st) return;
    var w = takeoverWords();
    bar.appendChild(h('span', { class: 'wp-handoff-text', text: w.text }));
    bar.appendChild(h('button', { class: 'btn btn-sm btn-ghost', type: 'button', text: w.button, disabled: !!S.busy['take/' + v.sid],
      title: w.hint,
      on: { click: function () { return takeControl(v.sid); } } }));
  }

  function takeControl(sid) {
    var busy = 'take/' + sid;
    if (S.busy[busy] || sid !== S.sid || !takeoverState(S.view, WEB)) return;
    S.busy[busy] = true;
    markDirty('task');
    return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/takeover', {}).then(function () {
      if (S.sid === sid && !S.loading) return reloadTask(false);
    }).finally(function () {
      delete S.busy[busy];
      if (S.sid === sid) markDirty('task');
    });
  }

  function questionBusyKey(q) {
    return q.hc ? 'handoff/' + q.sid + '/' + q.seq + '/' + (q.handoffEpoch || '') : 'q' + q.key;
  }

  function answerHandoff(q, text) {
    function currentView() { return webHere() && S.sid === q.sid ? S.view : null; }
    var busy = questionBusyKey(q);
    if (S.busy[busy] || !sameOpenHandoff(currentView(), q)) return;
    S.busy[busy] = true;
    markDirty('task');
    function readDialog(sid) {
      return api('GET', '/api/browser/state?session_id=' + encodeURIComponent(sid)).then(function (state) { return state.dialog; });
    }
    return sendHandoffAnswer(q, text, WEB, currentView, api, readDialog).then(function (result) {
      // 另一窗口先回答或程序重启时不会为这次点击再发事件，按账本同步两处按钮。
      if (result && !S.loading && sameOpenHandoff(currentView(), q)) return reloadTask(false);
    }, function (e) {
      if (e.handoffDialog && sameOpenHandoff(currentView(), q) && !WEB.open) setWebOpen(true, true);
      throw e;
    }).finally(function () {
      delete S.busy[busy];
      if (currentView()) markDirty('task');
    });
  }

  function answer(it, text) {
    if (!S.sid) return;
    S.busy['q' + it.key] = true;
    rerender();
    return api('POST', '/api/sessions/' + encodeURIComponent(S.sid) + '/message', { text: text }).then(function () {
      delete S.busy['q' + it.key];
      markDirty('task');
    }, function (e) { delete S.busy['q' + it.key]; rerender(); throw e; });
  }

  function renderArtifactLine(it) {
    return h('div', { class: 'note note-artifact' },
      h('span', { class: 'note-mark', 'aria-hidden': 'true' }, icon('check', 12)),
      h('span', { class: 'note-text' },
        h('span', { text: it.version > 1 ? '更新了 ' : '做好了 ' }),
        h('button', { class: 'linklike mono', type: 'button', text: it.path, title: '在右边预览',
          on: { click: function () { return openPreview(it.path, it.version); } } }),
        it.version > 1 ? h('span', { class: 'ver mono', text: 'v' + it.version }) : null));
  }

  function renderSummary(it) {
    // 用户看到这一行问过"是因为 compact 吗"：自动压的把原因写在这一行里；用户自己打 /compact 的写"已整理上下文"和用时、腾出了多少
    var hd = summaryHead(it);
    var d = h('details', { class: 'summary-block' + (it.manual ? ' is-manual' : '') },
      h('summary', { title: hd.tip }, h('span', { text: hd.title }), hd.meta ? h('span', { class: 'sum-meta', text: hd.meta }) : null));
    if (it.stats) {
      var stats = h('div', { class: 'sum-stats' });
      it.stats.split(' · ').forEach(function (label) { stats.appendChild(h('span', { text: label })); });
      d.appendChild(stats);
    }
    var md = h('div', { class: 'md' });
    setMarkdown(md, it.text);
    d.appendChild(md);
    return d;
  }

  /** 正在整理上下文（版本 26）：和"正在想…"同一个位置、同一个样子，带计时。排着还没动手时不计时。 */
  function renderCompactLive(it) {
    return h('div', { class: 'steps is-running is-empty compact-live', role: 'status' },
      h('div', { class: 'steps-line' },
        h('span', { class: 'steps-dot', 'aria-hidden': 'true' }),
        h('span', { class: 'steps-text', text: it.text }),
        it.since != null ? timeSpan('steps-time', { since: it.since }, false) : null));
  }

  /* ---------- 时间线：记忆、技能、提示 ---------- */

  var MEM_ICON = { add: 'memory', replace: 'memory', remove: 'x' };

  function renderMemoryNote(it) {
    var u = it.logId != null ? S.memUndo[str(it.logId)] : null;
    var undone = !!it.undone || !!(u && u.state === 'done');
    var text = memoryNoteText(it);
    var box = h('div', { class: 'note note-memory' + (undone ? ' is-undone' : '') },
      h('span', { class: 'note-mark', 'aria-hidden': 'true' }, icon(MEM_ICON[it.op] || 'memory', 12)),
      h('span', { class: 'note-text' },
        h('span', { class: 'mem-note-text', text: text, title: it.op === 'replace' && it.before ? '原来是：' + it.before : null }),
        undone ? h('span', { class: 'sr-only', text: '（已撤销）' }) : null,
        !undone && u && u.state === 'error' ? h('span', { class: 'note-why', role: 'alert', text: u.msg }) : null));
    if (it.logId != null) {
      var act = h('span', { class: 'note-act' });
      if (undone) act.appendChild(h('span', { class: 'tag', text: '已撤销' }));
      else {
        act.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', disabled: !!(u && u.state === 'busy'),
          text: u && u.state === 'busy' ? '正在撤销…' : '撤销', 'aria-label': '撤销：' + clip(text, 40),
          on: { click: function () { return undoMemory(it.logId, rerender); } } }));
      }
      box.appendChild(act);
    }
    return box;
  }

  /** 撤销一次记忆改动。结果记在 S.memUndo 里，after() 负责重画。出错时把后端那句话显示出来，不再往外抛。 */
  function undoMemory(logId, after) {
    var id = str(logId);
    var cur = S.memUndo[id];
    if (cur && (cur.state === 'busy' || cur.state === 'done')) return;
    S.memUndo[id] = { state: 'busy' };
    after();
    return api('POST', '/api/memories/undo', { log_id: logId }).then(function () {
      S.memUndo[id] = { state: 'done' };
      after(true);
    }, function (e) {
      S.memUndo[id] = { state: 'error', msg: (e && e.message) || '撤销没有成功。' };
      after(false);
    });
  }

  /** 技能提示条上的那句话。自己学的（后台回顾存的、改的）说法不一样，后面的按钮也不一样。 */
  function skillNoteText(it) {
    it = it || {};
    if (it.installed) return '装上了技能：';
    if (it.learned) return it.patched || it.updated ? '自己改进了一个技能：' : '自己学会了一个做法，存成了技能：';
    return it.patched ? '改了技能里的一处：' : it.updated ? '更新了技能：' : '存成了技能：';
  }

  function renderSkillNote(it) {
    var st = S.skillUndo[it.key] || '';
    var act = h('span', { class: 'note-act' });
    if (st === 'done') act.appendChild(h('span', { class: 'tag', text: it.patched || it.updated ? '已改回去' : '已删掉' }));
    else {
      // 自己学的：不认可可以当场撤掉（新学的删掉，改过的改回上一份）——和自动记下的记忆能"撤销"是一个道理
      if (it.learned && it.name) {
        var undoWord = it.patched || it.updated ? '改回去' : '不要这个';
        act.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', disabled: st === 'busy', text: st === 'busy' ? '正在处理…' : undoWord,
          'aria-label': undoWord + '：' + it.name, on: { click: function () { return undoLearned(it); } } }));
      }
      act.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '去技能页',
        'aria-label': '到技能页查看 ' + (it.name || ''), on: { click: function () { go('#/skills'); } } }));
    }
    return h('div', { class: 'note note-skill' + (st === 'done' ? ' is-undone' : '') },
      h('span', { class: 'note-mark', 'aria-hidden': 'true' }, icon('skill', 12)),
      h('span', { class: 'note-text' },
        h('span', { text: skillNoteText(it) }),
        h('span', { class: 'mono', text: it.name || '（没有名字）' }),
        it.description ? h('span', { class: 'muted', text: '  ' + clip(it.description, 80) }) : null),
      act);
  }

  /** 撤掉后台自己学的东西：新学的技能删掉；改过的技能改回上一份。 */
  function undoLearned(it) {
    var name = it.name, back = it.patched || it.updated;
    S.skillUndo[it.key] = 'busy';
    rerender();
    var req = back ? api('POST', '/api/skills/' + encodeURIComponent(name) + '/revert')
                   : api('DELETE', '/api/skills/' + encodeURIComponent(name));
    return req.then(function () {
      S.skillUndo[it.key] = 'done';
      toast(back ? '技能「' + name + '」改回上一份了。' : '技能「' + name + '」删掉了。', 'info');
      rerender();
    }, function (e) {
      delete S.skillUndo[it.key];
      rerender();
      throw e;
    });
  }

  function renderSuggest(it) {
    var sent = !!S.suggestSent[it.key];
    var busy = !!S.busy['sg' + it.key];
    var box = h('div', { class: 'note note-suggest' },
      h('span', { class: 'note-mark', 'aria-hidden': 'true' }, icon('spark', 12)),
      h('span', { class: 'note-text', text: it.text }));
    if (it.what === 'save_skill') {
      var act = h('span', { class: 'note-act' });
      if (it.done) act.appendChild(h('span', { class: 'tag', text: '已存成技能' }));
      else if (sent) act.appendChild(h('span', { class: 'tag', text: '已发送' }));
      else {
        act.appendChild(h('button', { class: 'btn btn-sm', type: 'button', disabled: busy, text: busy ? '正在发送…' : '存成技能',
          title: '在这个对话里让 Agent 把这次的做法存成技能，保存前还会问你',
          on: { click: function () { return saveAsSkill(it); } } }));
      }
      box.appendChild(act);
    }
    return box;
  }

  function saveAsSkill(it) {
    if (!S.sid || S.busy['sg' + it.key]) return;
    var key = 'sg' + it.key;
    S.busy[key] = true;
    rerender();
    return postMessage(S.sid, { text: '把这次的做法存成技能' }).then(function () {
      delete S.busy[key];
      S.suggestSent[it.key] = true;
      rerender();
    }, function (e) { delete S.busy[key]; rerender(); throw e; });
  }

  function updateJump() {
    var btn = $('jump-attention'), wrap = $('timeline-wrap');
    if (!btn) return;
    if (!wrap || !S.view || S.route !== 'task') { btn.hidden = true; if (wrap) wrap.classList.remove('has-jump'); return; }
    var cards = document.querySelectorAll('#timeline .needs-you');
    if (!cards.length) { btn.hidden = true; wrap.classList.remove('has-jump'); return; }
    var wr = wrap.getBoundingClientRect();
    var visible = false;
    for (var i = 0; i < cards.length; i++) {
      var r = cards[i].getBoundingClientRect();
      if (r.bottom > wr.top + 24 && r.top < wr.bottom - 24) { visible = true; break; }
    }
    btn.textContent = cards.length === 1 ? '有 1 件事等你确认' : '有 ' + cards.length + ' 件事等你确认';
    btn.hidden = visible;
    // 按钮浮在对话底部时，让它下面的文字淡出，免得叠在一起看不清
    wrap.classList.toggle('has-jump', !visible);
  }

  function jumpToAttention() {
    var card = document.querySelector('#timeline .needs-you');
    if (!card) return;
    if (card.scrollIntoView) card.scrollIntoView({ block: 'center', behavior: reducedMotion() ? 'auto' : 'smooth' });
    var b = card.querySelector('button:not([disabled])');
    if (b) setTimeout(function () { try { b.focus({ preventScroll: true }); } catch (e) { b.focus(); } }, 60);
  }

  function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  /* ---------------- 版本 40：动效的几个小帮手（样式在 app.css 最后一节） ---------------- */

  var MOTION_EASE = 'cubic-bezier(.22, 1, .36, 1)';   // 和样式里的 --motion-ease 是同一条
  var ARRIVE_MS = 240;                                  // --motion-duration

  /** 可以动：系统没选"减少动态效果"，而且浏览器有 Web Animations（没有的环境里一律直接到位）。 */
  function motionOK() {
    var root = document.documentElement;
    return !reducedMotion() && !!(root && typeof root.animate === 'function');
  }

  /** 换页：新的一页淡入、上移一点（.view-enter）。同一页重画不调它。 */
  function enterView(el) {
    if (!el || !el.classList || !motionOK()) return;
    el.classList.remove('view-enter');
    void el.offsetWidth;                                // 同一个元素连着进两次：让动画从头再来
    el.classList.add('view-enter');
  }

  /** 第一句话从首页发出去：输入框从页面中间落到底下，不是一下换了位置。发之前记下它在哪（S.dock），对话页出来以后从那里滑过来。 */
  function dockComposer() {
    var d = S.dock, el = $('task-composer');
    S.dock = null;
    if (!d || !el || !el.animate || !el.getBoundingClientRect || !motionOK() || Date.now() - d.at > 4000) return false;
    var to = el.getBoundingClientRect();
    if (!to.width || !d.width) return false;
    var dx = Math.round(d.left - to.left), dy = Math.round(d.top - to.top);
    if (!dx && !dy) return false;
    el.animate([{ transform: 'translate(' + dx + 'px, ' + dy + 'px)' }, { transform: 'none' }],
      { duration: 320, easing: MOTION_EASE });
    return true;
  }

  /** 对话里新出来的一条：淡入、上移一点。流式回答每来几个字整条重画，用负的延迟接着上一次的进度走，不从头再来。 */
  function arrive(el, born, entry) {
    if (!born || !el || !el.classList || !motionOK()) return;
    if (entry.type === 'item' && entry.item.kind === 'user') return;      // 你的话有自己的进场（bubble-in）
    var gone = Date.now() - born;
    if (gone >= ARRIVE_MS) return;
    el.classList.add('tl-enter');
    if (gone > 0 && el.style) el.style.animationDelay = '-' + gone + 'ms';
  }

  /* ---------------- 版本 40：少点一下——光标自己回到输入框，常用的事有快捷键 ---------------- */

  function isTyping(el) {
    if (!el || !el.tagName) return false;
    var tag = el.tagName.toLowerCase();
    return tag === 'input' || tag === 'textarea' || tag === 'select' || !!el.isContentEditable;
  }

  /** 有弹出来的东西开着（查找框、对话框、菜单、指令卡片、弹窗）。 */
  function overlayOpen() {
    var ids = ['palette', 'folder-dialog', 'keys-dialog', 'slash-card', 'slash-menu', 'hash-menu'].concat(MENUS);
    for (var i = 0; i < ids.length; i++) { var el = $(ids[i]); if (el && !el.hidden) return true; }
    return !!(document.querySelector && document.querySelector('dialog[open]'));
  }

  /**
   * 把光标放进这一页的输入框（首页的，或者对话里的）。
   * how 是 'key'：人按了快捷键，一定放。'view'：刚换到这一页，光标不在别的输入框里就放。
   * 不传：做完了、批准完了这类时刻，只有光标哪儿都不在（落在 body 上）才放——不从人正在用的按钮上抢。
   * 人正选着字（准备复制）、有弹出层、触屏（会把键盘顶出来）时都不动。
   * 不做"随手打字就进输入框"：中文输入法下第一个字母会原样漏进去。
   */
  function focusComposer(how) {
    var el = S.route === 'home' ? $('home-input') : S.route === 'task' ? $('composer-input') : null;
    if (!el || el.disabled || !el.focus) return false;
    if (how !== 'key') {
      if (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return false;
      if (overlayOpen()) return false;
      var a = document.activeElement;
      if (a === el) return true;
      if (a && a !== document.body && document.contains(a) && (how !== 'view' || isTyping(a))) return false;
      var picked = window.getSelection && window.getSelection();
      if (picked && !picked.isCollapsed) return false;
    }
    try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
    return true;
  }

  /**
   * 侧栏、右边面板是人自己点开点关的那一下，列宽滑过去（滑完把记号摘掉）。
   * 别的原因引起的列宽变化（换页、开合网页面板）不滑：网页面板要先定下画面区域多大，网页才按这个大小排版（webSize），
   * 一边滑一边量，量到的是半路上的宽度（test_panel_drag_ui 抓到的）。网页面板开着时也不滑（app.css 里排除了）。
   */
  function slideColumns() {
    if (!motionOK()) return;
    var b = document.body, app = $('app'), timer = 0;
    if (slideColumns.stop) slideColumns.stop(true);
    function stop(keep) {
      clearTimeout(timer);
      if (app) { app.removeEventListener('transitionend', ended); app.removeEventListener('transitioncancel', ended); }
      slideColumns.stop = null;
      if (keep !== true) b.classList.remove('cols-slide');
    }
    function ended(e) { if (e.target === app && e.propertyName === 'grid-template-columns') stop(); }
    b.classList.add('cols-slide');
    if (app) { app.addEventListener('transitionend', ended); app.addEventListener('transitioncancel', ended); }
    timer = setTimeout(stop, 600);          // 没有滑起来（窄窗口、网页面板开着）也要把记号摘掉
    slideColumns.stop = stop;
  }

  function toggleSide() {
    slideColumns();
    var mini = !document.body.classList.contains('side-mini');
    document.body.classList.toggle('side-mini', mini);
    try { localStorage.setItem('ca.side', mini ? 'mini' : ''); } catch (e) { /* 忽略 */ }
    syncCollapse();
  }

  function openKeys() {
    var d = $('keys-dialog'), list = $('keys-list');
    if (!d || !list) return;
    closeMenus(); closePalette();
    if (d.hidden) dialog.keysFocus = document.activeElement;
    clear(list);
    shortcutList(/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || '')).forEach(function (row) {
      list.appendChild(h('dt', null, row.keys.map(function (k) { return h('kbd', { text: k }); })));
      list.appendChild(h('dd', { text: row.does }));
    });
    d.hidden = false;
    syncScrim();
    var x = $('keys-close');
    if (x) x.focus();
  }

  function closeKeys() {
    var d = $('keys-dialog');
    if (!d || d.hidden) return false;
    d.hidden = true;
    syncScrim();
    var back = dialog.keysFocus;
    dialog.keysFocus = null;
    if (back && back.focus && document.contains(back) && back !== document.body) back.focus();
    else focusComposer();
    return true;
  }

  /** 展开步骤：高度从 0 滑到位。元素这时还没进页面，等下一帧量高度。 */
  function expandIn(el) {
    if (!el || !el.animate || !motionOK() || !window.requestAnimationFrame) return;
    window.requestAnimationFrame(function () {
      var tall = el.offsetHeight;
      if (!tall) return;
      el.style.overflow = 'hidden';
      var a = el.animate([{ height: '0px', opacity: 0 }, { height: tall + 'px', opacity: 1 }], { duration: ARRIVE_MS, easing: MOTION_EASE });
      a.onfinish = a.oncancel = function () { el.style.overflow = ''; };
    });
  }

  /** 点步骤那一行：收起时先把高度收到 0 再重画；展开时重画后滑开（renderStepsGroup 里看 S.stepsOpened）。 */
  function toggleSteps(key, box) {
    var body = box && box.querySelector ? box.querySelector('.steps-body') : null;
    if (S.open[key] && body && body.animate && motionOK()) {
      var closed = false;
      var finish = function () {
        if (closed) return;
        closed = true;
        S.open[key] = false;
        rerender();
      };
      body.style.overflow = 'hidden';
      var a = body.animate([{ height: body.offsetHeight + 'px', opacity: 1 }, { height: '0px', opacity: 0 }],
        { duration: 160, easing: MOTION_EASE, fill: 'forwards' });
      a.onfinish = finish;
      setTimeout(finish, 260);                          // 动画中途这一条被重画掉了，也要收得起来
      return;
    }
    S.open[key] = !S.open[key];
    S.stepsOpened = S.open[key] ? key : null;
    rerender();
  }

  /* ---------------- 右栏：计划、成品、详情、预览 ---------------- */

  function renderRight() {
    var v = S.view;
    if (!v) return;
    var lists = $('rp-lists'), pv = $('rp-preview');
    show(lists, !S.preview);
    show(pv, !!S.preview);
    if (S.preview) return;
    // 内容没变就不重画：流式输出时每帧都会走到这里，重画会抢走右栏里按钮的焦点
    var cur = S.sessions.filter(function (x) { return x.id === v.sid; })[0] || {};
    var srcs = Object.keys(v.hits || {}).length ? sourceList(v) : null;
    var sig = JSON.stringify([v.sid, v.todo, Object.keys(v.artifacts).map(function (k) { return [k, v.artifacts[k].length]; }),
      v.steps, v.revision, v.endpoint, S.wsId, cur.updated, cur.created,
      srcs ? srcs.list.map(function (x) { return x.n; }) : null, srcs && srcs.cited, S.srcFocus, Object.keys(v.grounding || {}).length]);
    if (sig === S.rightSig) return;
    S.rightSig = sig;

    // 来源：这个对话引用过的片段（Hspace 的脸面，放最上面）
    var srcSec = $('rp-sources-sec');
    show(srcSec, !!srcs);
    if (srcs) renderSources($('rp-sources'), v);
    // Hspace 的对话里，空的"计划""成品"不占地方
    var quiet = v.mode === 'hspace' || !!srcs;
    show($('rp-todo-sec'), !(quiet && !(v.todo && v.todo.length)));
    show($('rp-art-sec'), !(quiet && !Object.keys(v.artifacts || {}).length));

    var todo = clear($('rp-todo'));
    if (todo) {
      if (!v.todo || !v.todo.length) {
        todo.appendChild(h('p', { class: 'rp-empty', text: '事情超过三步时，Agent 会在这里列出计划，做完一步勾一步。' }));
      } else {
        var ol = h('ol', { class: 'todo' });
        var done = 0;
        v.todo.forEach(function (t) {
          var s = (t && t.status) || 'pending';
          if (s === 'done') done++;
          ol.appendChild(h('li', { class: 'todo-item td-' + s },
            h('span', { class: 'todo-mark', 'aria-hidden': 'true' }, s === 'done' ? svgCheck() : null),
            h('span', { class: 'todo-text', text: t && t.text }),
            s === 'doing' ? h('span', { class: 'todo-now', text: '正在做' }) : null,
            h('span', { class: 'sr-only', text: s === 'done' ? '（已完成）' : s === 'doing' ? '（正在做）' : '（未开始）' })));
        });
        todo.appendChild(h('p', { class: 'rp-count mono', text: done + ' / ' + v.todo.length }));
        todo.appendChild(ol);
      }
    }

    var arts = clear($('rp-artifacts'));
    if (arts) {
      var paths = Object.keys(v.artifacts || {});
      if (!paths.length) {
        arts.appendChild(h('p', { class: 'rp-empty', text: '做出来的文件会出现在这里，点一下就能预览。' }));
      } else {
        paths.sort(function (a, b) {
          var la = v.artifacts[a][v.artifacts[a].length - 1], lb = v.artifacts[b][v.artifacts[b].length - 1];
          return (lb.ts || 0) - (la.ts || 0);
        });
        var ul = h('ul', { class: 'artifacts' });
        paths.forEach(function (p) {
          var vers = v.artifacts[p];
          var last = vers[vers.length - 1];
          ul.appendChild(h('li', { class: 'art' },
            h('button', { class: 'art-open', type: 'button', title: '预览 ' + p, on: { click: function () { return openPreview(p, last.version); } } },
              h('span', { class: 'art-name', text: fileName(p) }),
              h('span', { class: 'art-path mono', text: p })),
            h('span', { class: 'art-side' },
              h('span', { class: 'ver mono', text: 'v' + last.version }),
              fileOpenSys(p, 'art-sys', '打开'),
              fileDownload(p, last.version, 'art-dl', '下载'))));
        });
        arts.appendChild(ul);
      }
    }

    var det = clear($('rp-details'));
    if (det) {
      var s = S.sessions.filter(function (x) { return x.id === v.sid; })[0] || {};
      var w = ws();
      var dl = h('dl', { class: 'details' });
      function row(k, val, mono) {
        if (val === '' || val == null) return;
        dl.appendChild(h('dt', { text: k }));
        dl.appendChild(h('dd', { class: mono ? 'mono' : null, text: val }));
      }
      row('文件夹', w ? w.name : '');
      row('开始于', formatTime(s.created));
      row('最后更新', formatTime(s.updated));
      row('模型回复', v.steps ? v.steps + ' 次' : '');
      row('改过要求', v.revision > 1 ? (v.revision - 1) + ' 次' : (s.revision > 1 ? (s.revision - 1) + ' 次' : ''));
      row('模型服务', v.endpoint, true);
      row('对话编号', v.sid, true);
      det.appendChild(dl);
      det.appendChild(h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删除这个对话',
        on: { click: deleteTask } }));
    }
  }

  function deleteTask() {
    if (!S.sid) return;
    if (!window.confirm('删除这个对话的记录？做出来的文件不会被删除。')) return;
    var sid = S.sid;
    return api('DELETE', '/api/sessions/' + encodeURIComponent(sid)).then(function () {
      drafts.delete('session/' + sid);
      if (S.draftKey.composer === 'session/' + sid) clearComposer('composer');
      S.sessions = S.sessions.filter(function (x) { return x.id !== sid; });
      go('#/new');
      toast('对话已删除。', 'info');
    });
  }

  function openPreview(path, version) {
    var fresh = !S.preview;
    S.preview = { path: path, version: version, sheet: 0, raw: false, ws: S.wsId };
    if (fresh) setTimeout(function () { enterView($('rp-preview')); }, 0);       // 从列表换成预览：这一块淡入（版本 40）
    if (!isWide()) { document.body.classList.add('show-right'); syncScrim(); }
    else if (!S.rightOpen) { slideColumns(); S.rightOpen = true; applyRight(); }
    var reading = loadPreview(S.preview, /\.(pdf|tiff?|bmp|png|jpe?g|gif|webp)$/i.test(path) ? 1 : null);
    if (S.view) renderTask();
    return reading;
  }

  function loadPreview(p, page, recognize, focus) {
    if (S.preview !== p || S.wsId !== p.ws) return;
    var ticket = p.ticket = {};
    p.loading = true;
    p.recognize = !!recognize;
    p.error = '';
    renderPreview();
    return api('GET', apiUrl('/api/preview', { workspace: p.ws, path: p.path, version: p.version,
      page: page, recognize: recognize ? 1 : null })).then(function (d) {
      if (S.preview !== p || p.ticket !== ticket) return;
      p.loading = false;
      p.data = d || {};
      renderPreview(focus);
    }, function (e) {
      if (S.preview !== p || p.ticket !== ticket) return;
      p.loading = false;
      p.error = (e && e.message) || '预览失败';
      renderPreview();
    });
  }

  function closePreview() {
    var had = !!S.preview;
    S.preview = null;
    clear($('rp-preview'));
    S.rightSig = null;
    renderRight();
    if (had) enterView($('rp-lists'));          // 从预览回到列表：这一块淡入（版本 40）
  }

  var KIND_TEXT = { xlsx: 'Excel 表格', xlsm: 'Excel 表格', docx: 'Word 文档', pptx: 'PPT', pdf: 'PDF',
    image: '图片', text: '文本', md: 'Markdown', csv: 'CSV 表格', unsupported: '暂不支持预览', error: '预览失败' };

  function previewGrid(rows, name) {
    var widths = rows.reduce(function (max, row) { return Math.max(max, (row.cells || row).length); }, 0);
    var labels = name ? h('tr', {}, h('th', { 'aria-label': '行号' })) : null;
    if (labels) {
      for (var i = 0; i < widths; i++) labels.appendChild(h('th', { scope: 'col', text: String.fromCharCode(65 + i) }));
    }
    var body = h('tbody');
    rows.forEach(function (row) {
      var tr = h('tr'), cells = row.cells || row;
      if (name) tr.appendChild(h('th', { scope: 'row', text: row.number }));
      for (var j = 0; j < (name ? widths : cells.length); j++) tr.appendChild(h('td', { text: cells[j] }));
      body.appendChild(tr);
    });
    return h('div', { class: 'pv-grid', tabindex: '0', role: 'region', 'aria-label': name || '文档表格' },
      h('table', {}, labels ? h('thead', {}, labels) : null, body));
  }

  function previewOffice(pv, p, d) {
    if (d.blocks) {
      var doc = h('article', { class: 'pv-text pv-doc' });
      d.blocks.forEach(function (b) {
        if (b.table) doc.appendChild(previewGrid(b.table));
        else doc.appendChild(h(b.level ? 'h' + Math.min(6, b.level + 1) : 'p', { text: b.text }));
      });
      pv.appendChild(doc);
      return;
    }
    var current = d.sheets[p.sheet];
    var tabs = h('div', { class: 'pv-sheets', role: 'group', 'aria-label': '工作表' });
    d.sheets.forEach(function (s, i) {
      tabs.appendChild(h('button', { type: 'button', class: 'trace-tab', 'aria-pressed': String(i === p.sheet),
        title: s.name, text: s.name, on: { click: function () {
          p.sheet = i;
          renderPreview('.pv-sheets [aria-pressed="true"]');
        } } }));
    });
    pv.appendChild(tabs);
    if (current.limited) pv.appendChild(h('p', { class: 'muted small', text: '表格仅预览前 100 行、20 列以内的部分内容，可切换原始文本或下载。' }));
    if (current.rows.length) pv.appendChild(h('div', { class: 'pv-text pv-sheet' }, previewGrid(current.rows, current.name)));
    else pv.appendChild(h('p', { class: 'muted small', text: current.limited ? '当前范围内没有可显示的行。' : '空工作表' }));
  }

  function previewPages(pv, p, d) {
    var input = h('input', { class: 'pv-page', type: 'text', inputmode: 'numeric', 'aria-label': '跳转到页，输入后回车',
      value: d.page, maxlength: '7', on: { blur: function () { input.value = d.page; }, keydown: function (e) {
        if (e.key !== 'Enter' || e.isComposing) return;
        e.preventDefault();
        e.stopPropagation();
        var n = Number(input.value.trim());
        if (!Number.isInteger(n) || n < 1 || n > d.pages || !/^\d+$/.test(input.value.trim())) {
          input.value = d.page;
          input.select();
          toast('请输入 1 至 ' + d.pages + ' 之间的页码。', 'info');
        } else return loadPreview(p, n, false, '.pv-page');
      } } });
    function nav(step, title) {
      var n = d.page + step, direction = step < 0 ? 'prev' : 'next';
      return h('button', { class: 'btn btn-icon btn-ghost pv-' + direction, type: 'button', title: title,
        'aria-label': title, disabled: n < 1 || n > d.pages,
        on: { click: function () { return loadPreview(p, n, false, n === 1 || n === d.pages ? '.pv-page' : '.pv-' + direction); } }
      }, icon('back', 16));
    }
    pv.appendChild(h('div', { class: 'pv-turn' }, nav(-1, '上一页'), input,
      h('span', { text: '/ ' + d.pages + ' 页' }), nav(1, '下一页')));
  }

  function renderPreview(focus) {
    var pane = $('rp-preview'), dialog = $('preview-dialog');
    if (!pane || !S.preview) return;
    show($('rp-lists'), false);
    show(pane, true);
    clear(pane);
    var p = S.preview;
    if (p.kind === 'part') { renderPartPreview(pane, p); return; }
    var large = dialog.open, pv = large ? clear(dialog) : pane;
    var d = p.data || {}, office = !!((d.blocks && d.blocks.length) || (d.sheets && d.sheets.length));
    function expand() {
      dialog.onclose = function () {
        if (dialog.open) return;
        clear(dialog);
        dialog.onclose = null;
        if (S.preview === p) renderPreview(document.activeElement === document.body ? '.pv-expand' : null);
      };
      dialog.showModal();
      renderPreview('.pv-collapse');
    }
    var head = h('div', { class: 'pv-head' },
      h('button', { class: 'btn btn-ghost btn-sm pv-collapse', type: 'button', text: large ? '收起预览' : '返回',
        on: { click: large ? function () { dialog.close(); } : closePreview } }),
      !large && !p.error ? h('button', { class: 'btn btn-ghost btn-sm pv-expand', type: 'button',
        'aria-label': '放大预览', title: '放大预览', on: { click: expand } }, icon('M2 6V2h4M10 2h4v4M14 10v4h-4M6 14H2v-4', 15), '放大') : null,
      !p.error && previewIsCurrent(p) ? fileOpenSys(p.path, 'btn btn-sm pv-sys', '打开') : null,
      !p.error ? fileDownload(p.path, p.version, 'btn btn-sm', '下载') : null);
    pv.appendChild(head);
    pv.appendChild(h('div', { class: 'pv-title' },
      h('span', { class: 'pv-name', text: fileName(p.path) }),
      p.version ? h('span', { class: 'ver mono', text: 'v' + p.version }) : null));
    if (p.path !== fileName(p.path)) pv.appendChild(h('div', { class: 'pv-path mono', text: p.path }));
    (large ? dialog : $('rightpane')).scrollTop = 0;
    if (p.loading) { pv.appendChild(h('p', { class: 'muted', role: 'status', text: p.recognize ? '正在本机识别…' : '正在读取…' })); return; }
    if (p.error) { pv.appendChild(h('p', { class: 'form-error', text: p.error })); return; }
    var kind = KIND_TEXT[d.kind] || d.kind;
    var actions = h('div', { class: 'pv-actions' }, h('span', { class: 'muted small', text: kind || '文件' }));
    pv.appendChild(actions);
    if (d.kind === 'pdf' && d.pages) actions.appendChild(h('button', { type: 'button', class: 'btn btn-ghost btn-sm pv-pdf',
      text: d.page ? '文字摘录' : '返回原页', on: { click: function () {
        if (d.page) p.returnPage = d.page;
        return loadPreview(p, d.page ? null : p.returnPage || 1, false, '.pv-pdf');
      } } }));
    if (office) actions.appendChild(h('button', { type: 'button', class: 'btn btn-ghost btn-sm pv-raw',
      text: p.raw ? (d.blocks ? '文档视图' : '表格视图') : '原始文本',
      on: { click: function () { p.raw = !p.raw; renderPreview('.pv-raw'); } } }));
    if (d.page) {
      if (d.pages > 1) previewPages(pv, p, d);
      if (d.image) pv.appendChild(h('img', { class: 'pv-scan', src: d.image, alt: '第 ' + d.page + ' 页' }));
    }
    if (d.can_recognize) {
      var label = d.page ? '识别此页文字' : '识别图片文字';
      actions.appendChild(h('button', { class: 'btn btn-ghost btn-sm pv-ocr', type: 'button',
        text: p.recognize ? '仅看原文' : label, title: p.recognize ? '重新加载原文' : '在本机识别，不修改文件',
        on: { click: function () { return loadPreview(p, d.page, !p.recognize, '.pv-ocr'); } } }));
    }
    if (d.truncated) pv.appendChild(h('p', { class: 'muted small', text: '这里只显示部分内容，完整内容请下载查看。' }));
    if (d.note) pv.appendChild(h('p', { class: 'muted small', text: d.note }));
    if (office && !p.raw) previewOffice(pv, p, d);
    else if (d.text) pv.appendChild(h('pre', { class: 'pv-text', text: str(d.text) }));
    else if (!d.image) pv.appendChild(h('p', { class: 'muted', text: '没有可显示的文字。可下载原件查看。' }));
    if (focus) {
      var target = pv.querySelector(focus);
      if (target) target.focus();
    }
  }

  /* ---------------- 输入框 ---------------- */

  // 草稿只驻留当前页面内存。新建页按项目和模式隔离，已有对话按会话隔离。
  var drafts = new Map();
  function homeDraftKey() { return 'home/' + S.wsId + '/' + S.mode; }

  function readDraft(which) {
    var input = composerFor(which).input;
    return { text: input ? input.value : '', images: S.images[which].slice(), files: S.files[which].slice(), deep: !!S.deep[which],
      literal: SL.off[which], pending: HP.pending[which], escaped: HP.off[which] };
  }

  function saveDraft(key, draft) {
    if (!key || !(draft.text || draft.files.length || draft.images.length || draft.deep)) return;
    drafts.set(key, draft);
    var bytes = 0;
    drafts.forEach(function (d) { d.images.forEach(function (img) { bytes += img.size || 0; }); });
    // 单个草稿图片上限 20 MB。隐藏的草稿最多 12 份、图片合计最多 32 MB。
    while (drafts.size > 12 || bytes > 32 * 1024 * 1024) {
      var oldest = drafts.keys().next().value;
      drafts.get(oldest).images.forEach(function (img) { bytes -= img.size || 0; });
      drafts.delete(oldest);
      toast('临时草稿空间已满，已清除最早的草稿。', 'info');
    }
  }

  function closeComposerOverlays(which) {
    if (S.tplForm[which]) closeTplForm(which);
    if (SL.which === which) closeSlash();
    if (SL.card === which) closeSlashCard(false);
    if (HP.which === which) closeHash();
  }

  function switchDraft(which, key) {
    var old = S.draftKey[which];
    if (old === key) return;
    closeComposerOverlays(which);
    S.draftKey[which] = key;
    if (!old) return;
    var saved = drafts.get(key);
    drafts.delete(key);
    saveDraft(old, readDraft(which));
    restoreDraft(which, saved);
  }

  function restoreDraft(which, saved) {
    var input = composerFor(which).input;
    if (input) input.value = saved ? saved.text : '';
    SL.off[which] = !!(saved && saved.literal);
    HP.pending[which] = saved && saved.pending;
    HP.off[which] = saved && saved.escaped;
    S.images[which] = saved ? saved.images : [];
    S.files[which] = saved ? saved.files : [];
    S.deep[which] = !!(saved && saved.deep);
    renderThumbs(which);
    renderFiles(which);
    if (which === 'composer') {
      autosize(input);
      renderRecoveredDrafts();
    }
  }

  // 未确认送达的内容仍是本页草稿，不能当成服务端队列重新执行。
  var recoveredId = 0;
  function keepForReview(key, draft) {
    draft.recoverFor = key;
    saveDraft('recover/' + (++recoveredId), draft);
  }

  function renderRecoveredDrafts() {
    var box = $('composer-recover'), key = S.draftKey.composer;
    if (!box) return;
    var entries = Array.from(drafts.entries()).filter(function (entry) { return entry[1].recoverFor === key; });
    clear(box);
    box.hidden = !entries.length;
    if (!entries.length) return;
    var next = entries[0];
    var label = entries.length + ' 条草稿待核对。请先查看对话和队列，取回后不会自动发送。';
    box.appendChild(h('div', { class: 'queue-head' }, h('span', { class: 'queue-title', text: label }),
      h('button', { class: 'btn btn-sm', type: 'button', text: '取回草稿', title: '保留当前输入，取回最早一条',
        on: { click: function () {
          if (key !== S.draftKey.composer || !drafts.has(next[0])) { renderRecoveredDrafts(); return; }
          closeComposerOverlays('composer');
          drafts.delete(next[0]);
          keepForReview(key, readDraft('composer'));
          restoreDraft('composer', next[1]);
          renderDeep();
          $('composer-input').focus();
        } } })));
  }

  function hasUpload(which, slot) {
    if (S.files[which].indexOf(slot) >= 0) return true;
    return Array.from(drafts.values()).some(function (d) { return d.files.indexOf(slot) >= 0; });
  }

  function composerFor(which) {
    return which === 'home'
      ? { input: $('home-input'), send: $('home-send'), thumbs: $('home-images'), files: $('home-files'), mode: $('home-mode'), plus: $('home-plus') }
      : { input: $('composer-input'), send: $('composer-send'), thumbs: $('composer-images'), files: $('composer-files'), mode: $('composer-mode'), plus: $('composer-plus') };
  }

  function autosize(el) {
    if (!el) return;
    el.style.height = 'auto';
    var max = Math.max(120, Math.floor(window.innerHeight * 0.4));
    el.style.height = Math.min(el.scrollHeight + 2, max) + 'px';
  }

  function bindComposer(which) {
    var c = composerFor(which);
    if (!c.input) return;
    c.input.setAttribute('aria-controls', 'slash-menu');
    c.input.setAttribute('aria-autocomplete', 'list');
    c.input.setAttribute('aria-expanded', 'false');
    c.input.addEventListener('keydown', guard(function (e) {
      if (hashKey(which, e)) return;
      if (slashKey(which, e)) return;
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        // 回车只发送，不当"停止"用：输入框空着时按回车什么都不做
        if (!hasContent(which)) return;
        e.caSent = true;              // 这一下是发消息：后面的全局快捷键（Ctrl + Enter 批准）不许再接着用它
        return send(which);
      }
    }));
    // Esc 可把本句当普通文字；全选再输入是新草稿，不能把下一条 / 指令发给模型。
    var replaceLiteral = false;
    c.input.addEventListener('beforeinput', function (e) {
      replaceLiteral = SL.off[which] && /^insert/.test(e.inputType) && c.input.value.length > 0 &&
        c.input.selectionStart === 0 && c.input.selectionEnd === c.input.value.length;
    });
    c.input.addEventListener('input', function () {
      if (SL.card === which) closeSlashCard(false);
      if (replaceLiteral) SL.off[which] = false;
      replaceLiteral = false;
      if (which !== 'home') autosize(c.input);
      updateSendBtn(which);
      slashUpdate(which);
      hashUpdate(which);
    });
    // 输入法组字结束时 input 事件可能已经过去了，补一次
    c.input.addEventListener('compositionend', function () { slashUpdate(which); hashUpdate(which); });
    // 光标左右移动、点到别处：# 菜单跟着开关
    c.input.addEventListener('keyup', function (e) { if (/^(ArrowLeft|ArrowRight|Home|End)$/.test(e.key)) hashUpdate(which); });
    c.input.addEventListener('click', function () { if (HP.which === which || hashQuery(c.input.value, c.input.selectionStart) || workspaceQuery(c.input.value, c.input.selectionStart)) hashUpdate(which); });
    c.input.addEventListener('blur', function () {
      setTimeout(function () {
        if (SL.which === which && document.activeElement !== c.input) closeSlash();
        if (HP.which === which && document.activeElement !== c.input) closeHash();
      }, 0);
    });
    c.input.addEventListener('paste', guard(function (e) {
      var cd = e.clipboardData;
      var files = [];
      var items = (cd && cd.items) || [];
      for (var i = 0; i < items.length; i++) {
        if (items[i].kind === 'file') { var f = items[i].getAsFile(); if (f) files.push(f); }
      }
      if (!files.length && cd && cd.files && cd.files.length) files = Array.prototype.slice.call(cd.files);
      if (files.length) { e.preventDefault(); addFiles(which, files, 'paste'); }
    }));
    if (c.send) c.send.addEventListener('click', guard(function () { return send(which); }));
    if (which === 'composer') $('composer-stop').addEventListener('click', guard(function () {
      if (sendMode(composerStatus(which), false) === 'stop') return stopTask(which);
    }));
    if (c.plus) c.plus.addEventListener('click', guard(function (e) { openPlusMenu(which, e.currentTarget); }));
    on(which + '-at', 'click', function () { beginReference(which); });
  }

  /** 输入框所在的对话现在是什么状态。新对话页永远是 idle。 */
  function composerStatus(which) {
    if (!(which === 'composer' && S.sid && S.view)) return 'idle';
    // 正在整理上下文：和正在做事一样——输入框空着时按钮是"停止"，这时说的话排在后面（版本 26）
    if (S.view.compacting && !isActive(S.view.status || 'idle')) return 'running';
    return S.view.status || 'idle';
  }

  function hasContent(which) {
    var c = composerFor(which);
    return !!(c.input && c.input.value.trim()) || S.images[which].length > 0 || S.files[which].length > 0;
  }

  /** 发送按钮：有内容时是"发送"（箭头）；对话正在做事、输入框空着时是"停止"。上传中不能发。 */
  function updateSendBtn(which) {
    var c = composerFor(which);
    if (!c.send) return;
    var status = composerStatus(which);
    var mode = sendMode(status, hasContent(which));
    var att = attachState(S.files[which]);
    var stopping = which === 'composer' && S.stopping[S.sid] && !openHumanCheck(S.view);
    var busy = !!S.busy['send-' + which] || stopping;
    var stop = mode === 'stop';
    c.send.classList.toggle('is-stop', stop);
    // 有草稿或附件时保留方块，不能为了停止而先清空或发出手头的内容。
    if (which === 'composer') {
      var extra = $('composer-stop');
      extra.hidden = stop || sendMode(status, false) !== 'stop';
      extra.disabled = !!stopping;
      extra.setAttribute('aria-label', stopping ? '正在停止' : '停止');
      extra.title = stopping ? '等待当前操作退出' : '停止并保留草稿（Esc）';
    }
    var label = stop ? (stopping ? '正在停止' : '停止') : '发送';
    var tip = stopping ? '等待当前操作退出' : stop ? '停止（输入框里按 Esc 也可以）。点「继续」接着做。'
      : att.uploading ? '文件还在上传，传完才能发送' : '发送（回车）';
    c.send.setAttribute('aria-label', label);
    c.send.title = tip;
    c.send.disabled = !!busy || (!stop && att.uploading > 0);
  }

  function addImages(which, files) {
    var list = S.images[which];
    // 当前模型看不了图：不加进附件，直接告诉用户后端给的那句原话
    var g = gate('image_input');
    if (!g.ok && files && files.length) { toast(gateText(g, '看图片附件') + g.fallback); return; }
    Array.prototype.forEach.call(files, function (f) {
      if (!/^image\/(png|jpe?g|gif|webp|bmp)$/.test(f.type)) { toast('只能添加 PNG、JPG、GIF、WebP 图片。'); return; }
      if (f.size > MAX_IMAGE_BYTES) { toast('图片「' + f.name + '」超过 5 MB，换一张小一点的。'); return; }
      if (list.length >= MAX_IMAGES) { toast('一次最多带 ' + MAX_IMAGES + ' 张图片。'); return; }
      var slot = { name: f.name, url: '', size: f.size };
      list.push(slot);
      var r = new FileReader();
      r.onload = function () { slot.url = String(r.result || ''); renderThumbs(which); };
      r.onerror = function () {
        function remove(x) { return x !== slot; }
        drafts.forEach(function (d) { d.images = d.images.filter(remove); });
        S.images[which] = S.images[which].filter(remove);
        toast('读不了这张图片。'); renderThumbs(which);
      };
      r.readAsDataURL(f);
    });
    renderThumbs(which);
  }

  function renderThumbs(which) {
    var box = composerFor(which).thumbs;
    if (!box) return;
    clear(box);
    var list = S.images[which];
    box.hidden = !list.length;
    list.forEach(function (img) {
      box.appendChild(h('span', { class: 'thumb' },
        img.url && /^data:image\//.test(img.url) ? h('img', { src: img.url, alt: img.name }) : h('span', { class: 'thumb-wait', text: '…' }),
        h('button', { class: 'thumb-x', type: 'button', 'aria-label': '去掉这张图片', text: '×',
          on: { click: function () { S.images[which] = S.images[which].filter(function (x) { return x !== img; }); renderThumbs(which); } } })));
    });
    updateSendBtn(which);
  }

  var fileSeq = 0;
  var uploadQueue = [], uploadingNow = 0;

  function pumpUploads() {
    while (uploadQueue.length && uploadingNow < 3) {
      var next = uploadQueue.shift();
      if (!hasUpload(next.which, next.slot)) continue;
      uploadingNow++;
      uploadOne(next.which, next.slot).then(finishUpload, finishUpload);
    }
  }

  function finishUpload() {
    uploadingNow--;
    pumpUploads();
  }

  function queueUpload(which, slot) {
    slot.state = 'uploading';
    slot.error = '';
    uploadQueue.push({ which: which, slot: slot });
    pumpUploads();
  }

  /** 菜单、拖入、粘贴都先检查整批，避免只发出一部分。 */
  function addFiles(which, list, source) {
    var parts = attachmentPlan(list, S.images[which].length, S.files[which].length, source);
    if (parts.error) { toast(parts.error); return; }
    if (parts.others.length && S.uploadMissing) { toast(UPLOAD_MISSING); return; }
    if (parts.others.length && !S.wsId) { toast('先添加一个文件夹。'); return; }
    var limit = uploadLimit(S.info);
    var tooBig = parts.others.find(function (f) { return f.size > limit; });
    if (tooBig) { toast(tooBigText(tooBig.name, limit) + '这一批未添加。'); return; }
    if (parts.notice) toast(parts.notice, 'info');
    if (parts.images.length) addImages(which, parts.images);
    if (!parts.others.length) return;
    parts.others.forEach(function (f) {
      if (!f.size && f.type === '' && !/\.[^.\/]+$/.test(f.name || '')) {
        toast('「' + (f.name || '这个') + '」像是一个文件夹。要处理整个文件夹，请点「＋ → 添加已有文件夹」。');
        return;
      }
      var slot = { id: ++fileSeq, name: str(f.name) || '文件', size: f.size, state: 'uploading', path: '', error: '', file: f, ws: S.wsId };
      S.files[which].push(slot);
      queueUpload(which, slot);
    });
    renderFiles(which);
  }

  function uploadOne(which, slot) {
    var alive = function () { return hasUpload(which, slot); };
    return fetch(uploadUrl(slot.ws, slot.name), {
      method: 'POST', cache: 'no-store', body: slot.file,
      headers: { 'X-Token': S.token, 'Content-Type': 'application/octet-stream' }
    }).then(function (r) {
      return r.text().then(function (txt) {
        var d = null;
        try { d = txt ? JSON.parse(txt) : null; } catch (e) { d = null; }
        if (!r.ok) {
          var msg = uploadErrorText(r.status, d);
          if (msg === UPLOAD_MISSING) S.uploadMissing = true;
          throw new Error(msg);
        }
        if (!d || !d.path) throw new Error('上传没有成功，请再试一次。');
        return d;
      });
    }, function () {
      throw new Error('连不上 Agent 程序，文件没有传上去。');
    }).then(function (d) {
      if (!alive()) return;
      slot.state = 'done';
      slot.path = str(d.path);
      if (d.name) slot.name = str(d.name);
      if (d.size != null && !isNaN(d.size)) slot.size = Number(d.size);
      slot.file = null;
      renderFiles(which);
    }, function (e) {
      if (!alive()) return;
      slot.state = 'error';
      slot.error = (e && e.message) || '上传没有成功。';
      renderFiles(which);
    });
  }

  function removeFile(which, slot) {
    S.files[which] = S.files[which].filter(function (x) { return x !== slot; });
    renderFiles(which);
    var c = composerFor(which);
    if (c.input) c.input.focus();
  }

  /** 输入框上方的文件小卡片：名字、大小、×；上传中转圈，失败给一句话和"重试"。 */
  function renderFiles(which) {
    var box = composerFor(which).files;
    if (box) {
      clear(box);
      var list = S.files[which];
      box.hidden = !list.length;
      if (list.length > 1) {
        var progress = attachState(list);
        var label = progress.paths.length === list.length ? '已添加 ' + list.length + ' 份文件' :
          '已添加 ' + progress.paths.length + ' / ' + list.length + ' 份文件';
        if (progress.uploading) label += ' · ' + progress.uploading + ' 份上传中';
        if (progress.failed) label += ' · ' + progress.failed + ' 份失败，请重试或移除';
        box.appendChild(h('div', { class: 'att-summary' + (progress.failed ? ' att-failed' : ''), role: 'status', text: label }));
      }
      list.forEach(function (f) {
        var meta = f.state === 'uploading' ? '正在上传…' : f.state === 'error' ? '没传上去' : (f.size != null ? formatSize(f.size) : '');
        if (f.state === 'done') {
          var directory = f.path && f.path.indexOf('/') >= 0 ? f.path.slice(0, f.path.lastIndexOf('/')) : '';
          meta = [f.reference ? '@ 引用' : '已上传', f.reference && directory, meta].filter(Boolean).join(' · ');
        }
        var chip = h('div', { class: 'att is-' + f.state + (f.reference ? ' is-reference' : ''), title: f.state === 'error' ? f.error : (f.path || f.name),
          role: f.state === 'error' ? 'alert' : null },
          h('span', { class: 'att-icon', 'aria-hidden': 'true' }, f.state === 'uploading' ? h('span', { class: 'att-spin' }) : icon(IC_FILE, 14)),
          h('span', { class: 'att-text' },
            h('span', { class: 'att-name', text: f.name }),
            h('span', { class: 'att-meta' + (f.state === 'error' ? ' att-err' : ''), text: f.state === 'error' ? f.error : meta })));
        if (f.state === 'error' && f.file && !S.uploadMissing) {
          chip.appendChild(h('button', { class: 'att-retry', type: 'button', text: '重试', 'aria-label': '重新上传「' + f.name + '」',
            on: { click: function () { queueUpload(which, f); renderFiles(which); } } }));
        }
        chip.appendChild(h('button', { class: 'att-x', type: 'button', 'aria-label': '去掉「' + f.name + '」', title: '去掉', text: '×',
          on: { click: function () { removeFile(which, f); } } }));
        box.appendChild(chip);
      });
    }
    updateSendBtn(which);
  }

  /** 清掉一个输入框的附件（发出去之后、换了对话之后）。 */
  function clearAttachments(which) {
    S.images[which] = [];
    S.files[which] = [];
    renderThumbs(which);
    renderFiles(which);
  }

  function pickFiles(which) {
    var f = $('file-any');
    if (!f) return;
    f.setAttribute('data-for', which);
    f.click();
  }

  function beginReference(which) {
    var input = composerFor(which).input;
    if (!input || !S.wsId) { toast('请先选择工作区。'); return; }
    if (parseSlash(input.value)) { toast('请先完成指令，再用 @ 引用文件。', 'info'); input.focus(); return; }
    var caret = input.selectionEnd, before = input.value.slice(0, caret);
    input.focus();
    HP.off[which] = null;
    if (!workspaceQuery(input.value, caret)) input.setRangeText(/[a-z0-9_.+-]$/i.test(before) ? ' @' : '@', caret, caret, 'end');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  /** 上传会复制文件。@ 只引用工作区现有文件。 */
  function openPlusMenu(which, btn) {
    openPop('plus-menu', btn, function (m) {
      m.appendChild(menuItem('上传附件', '从电脑选择，保存副本到「上传」目录，最多 20 份', function () { pickFiles(which); }));
      var img = gate('image_input');
      var imgItem = menuItem('添加图片', img.ok ? (img.by_ocr ? '本机认字' : '直接看图') + '，超过 4 张或单张大于 5 MB 时按文件保存'
        : gateText(img, '看图片附件'), function () { pickImages(which); });
      if (!img.ok) {
        imgItem.disabled = true;
        imgItem.setAttribute('aria-disabled', 'true');
        if (img.fallback) imgItem.appendChild(h('span', { class: 'mi-desc mi-fallback', text: img.fallback }));
      }
      m.appendChild(imgItem);
      m.appendChild(h('div', { class: 'menu-sep', role: 'separator' }));
      m.appendChild(menuItem('新建文件夹', '在本机创建并打开新项目', function () { openFolderDialog(true); }));
      m.appendChild(menuItem('添加已有文件夹', which === 'composer' ? '在那个文件夹里开一个新对话' : '让它读写你电脑上的一个文件夹',
        function () { return connectFolder(); }));
      m.appendChild(h('div', { class: 'menu-sep', role: 'separator' }));
      m.appendChild(menuItem('提示词模板', '搜索、填空、编辑，只放进草稿', function () { return browseTemplates(which); }));
      m.appendChild(menuItem('指令…', '新对话、整理、记住、换主题等', function () { openSlashFromButton(which); }));
    });
  }

  /** 往一个已有任务里发一条消息。输入框发送和"存成技能"按钮都走这里。 */
  function postMessage(sid, body, approvalAtSubmit) {
    var seq0 = viewSeq(sid), pick = SL.resumePick;
    return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/message', Object.assign({}, body, { with_turn: true }), null, approvalAtSubmit).then(function (r) {
      if (pick && pick.sid === sid && SL.resumePick === pick) {
        dismissResumeTip();
        SL.resumePick = null;
      }
      // 这一轮还没做完：这句话排着了（docs/进度和排队.md），输入框上面那一栏会显示
      if (r && r.queued) {
        if (S.view && S.sid === sid && Array.isArray(r.queue)) { S.view.queue = normalizeQueue(r.queue); markDirty('task'); }
        return;
      }
      // 进度流可能晚于发言回执。方块首次亮起就要指向新一轮，迟到的回执也不能覆盖更新的轮次。
      if (r && typeof r.turn_seq === 'number' && S.view && S.sid === sid) {
        S.view.turnSeq = Math.max(S.view.turnSeq || 0, r.turn_seq);
      }
      // 先乐观地显示"运行中"；但如果请求返回前事件已经到了（模型很快时会这样），以事件为准，
      // 否则会把已经做完的对话一直显示成"运行中"
      if (S.view && S.sid === sid && viewSeq(sid) === seq0 && !isActive(S.view.status)) { S.view.status = 'running'; S.view.reason = ''; markDirty('task'); }
    });
  }

  /** 当前打开的对话已经收到的最后一个事件序号；不是这个对话就返回 -1。 */
  function viewSeq(sid) {
    return S.view && S.sid === sid && typeof S.view.lastSeq === 'number' ? S.view.lastSeq : -1;
  }

  /** 发送。opts = {text, skill}：技能指令用，text 代替输入框里的文字。 */
  function send(which, opts) {
    var c = composerFor(which);
    if (!c.input || S.busy['send-' + which] || (which === 'composer' && S.stopping[S.sid] && !openHumanCheck(S.view))) return;
    var status = composerStatus(which);
    // 正在做事、输入框空着：这个按钮是"停止"
    if (sendMode(status, hasContent(which)) === 'stop') return stopTask(which);
    if (V.state !== 'idle' && V.which === which) {
      toast(V.state === 'transcribing' ? '正在识别语音，识别完再发送。' : '正在录音。先点麦克风按钮结束录音，看一眼文字再发送。', 'info');
      return;
    }
    // 点发送时浏览器会先触发失焦并关掉列表，按原草稿判断是否还有待选择的引用。
    var pending = HP.pending[which];
    if (pending && pending.value === c.input.value) {
      c.input.focus();
      c.input.setSelectionRange(pending.end, pending.end);
      if (HP.which !== which) hashUpdate(which);
      toast('请先选中要引用的文件，或按 Esc 将 @ 保留为普通文字。', 'info');
      return;
    }
    // 输入框里是指令：执行它（技能指令会带着 opts 回到这里）；不是任何指令就照常发出去
    if (!opts) {
      var sr = slashSubmit(which);
      if (sr) return sr.then ? sr : undefined;
    }
    opts = opts || {};
    var skill = opts.skill || '';
    var text = opts.text != null ? str(opts.text).trim() : c.input.value.trim();
    var imgs = S.images[which];
    if (imgs.some(function (x) { return !x.url; })) { toast('图片还在读取，稍等一下再发。', 'info'); return; }
    var att = attachState(S.files[which]);
    if (att.uploading) { toast('文件还在上传，传完再发。', 'info'); return; }
    if (att.failed) { toast('有文件没传上去。点「重试」，或者点 × 去掉它再发。'); return; }
    if (!S.wsId) { toast('先添加一个文件夹。'); return; }
    // 文件传到了当时所在的空间；空间换了，路径就对不上了
    var stale = S.files[which].filter(function (f) { return f.ws !== S.wsId; });
    if (stale.length) {
      S.files[which] = S.files[which].filter(function (f) { return f.ws === S.wsId; });
      renderFiles(which);
      toast('换了文件夹，有 ' + stale.length + ' 个文件没有带过来。需要的话再添加一次。');
      return;
    }
    var images = imgs.map(function (x) { return x.url; });
    var files = attachState(S.files[which]).paths;
    if (!text && !images.length && !files.length && !skill) { c.input.focus(); return; }
    var plain = which === 'composer' && S.sid && opts.text == null && !skill && !images.length && !files.length;
    var handoff = plain && openHumanCheck(S.view);
    if (handoff && text === HANDOFF_DONE) {
      setInput(which, '');
      toast('请点原任务卡上的“我做完了，继续”交还网页。', 'info');
      var activeCard = document.querySelector('#timeline .hc-card');
      if (activeCard && activeCard.scrollIntoView) activeCard.scrollIntoView({ block: 'center' });
      return;
    }
    if (plain && text === '继续' &&
        (handoff || (SL.resumePick && SL.resumePick.sid === S.sid) || canResume(status, S.view && S.view.queue.length))) {
      var resumeSid = S.sid;
      setInput(which, '');
      var pick = SL.resumePick;
      if (handoff && (!pick || pick.sid !== resumeSid || !pick.handoffSeq)) {
        pick = SL.resumePick = { sid: resumeSid, handoffSeq: handoff.seq };
      }
      var work;
      if (pick && pick.sid === resumeSid && pick.handoffSeq) {
        // 只在重新读取原提问后显示任务网页；“继续”不是员工已完成这一步的答复。
        pick.reveal = true;
        if (S.loading) return;
        work = reloadTask(false);
      } else {
        work = control('resume');
      }
      return work.catch(function (err) {
        if (pick) pick.reveal = false;
        if (!c.input.value && S.sid === resumeSid) setInput(which, text);
        throw err;
      });
    }
    S.busy['send-' + which] = true;
    updateSendBtn(which);
    closeSlash();
    var body = messageBody(text, { images: images, files: files, skill: skill });
    // 深入研究：开关开着或者 /深入，只对这一条有效
    var deep = S.mode === 'hspace' && (opts.deep || S.deep[which]);
    body = withDepth(body, deep);
    var p, sentKey = S.draftKey[which], snap = readDraft(which);
    if (which === 'home' || !S.sid) {
      var wsId = S.wsId;
      var homeBox = which === 'home' ? $('home-composer') : null;
      if (homeBox && homeBox.getBoundingClientRect) {
        var at = homeBox.getBoundingClientRect();
        S.dock = { left: at.left, top: at.top, width: at.width, at: Date.now() };
      }
      var extra = { workspace_id: wsId, with_turn: true };
      // 新建对话时带上模式和（Hspace 里）选中的资料库；老后端不带
      if (S.modes.length) {
        extra.mode = S.mode;
        if (S.mode === 'hspace') Object.assign(extra, scopeBody(getScope('home')));
      }
      p = api('POST', '/api/sessions', Object.assign(extra, body)).then(function (s) {
        s = s && s.session ? s.session : s;
        if (!s || !s.id) throw new Error('对话没有建起来，请再试一次。');
        if (!s.title) s.title = clip(text || (files.length ? fileName(files[0]) : '') || (skill ? '技能：' + skill : ''), 20);
        if (S.modes.length && !s.mode) s.mode = extra.mode;
        if (S.draftKey[which] === sentKey && !S.sessions.some(function (x) { return x.id === s.id; })) S.sessions.unshift(s);
        return s;
      }).then(function (s) {
        // 请求在途时可能已经换了项目、模式或开始写新草稿。只清除确实发出的那一份。
        var active = S.draftKey[which] === sentKey;
        var current = active ? readDraft(which) : drafts.get(sentKey);
        function same(a, b) { return a.length === b.length && a.every(function (item, i) { return item === b[i]; }); }
        if (current && current.text === snap.text && same(current.images, snap.images) && same(current.files, snap.files)) {
          if (active) clearComposer(which); else drafts.delete(sentKey);
        }
        if (active && S.route === 'home') go('#/task/' + encodeURIComponent(s.id));
      });
    } else {
      // 已有的对话：输入框马上清空，可以接着打下一句（上一句还在路上时回车也不会丢）；
      // 几句连着发时一句一句按顺序送出去；没发成就把这句话和附件放回输入框
      var sid = S.sid;
      clearComposer(which);
      delete S.busy['send-' + which];
      if (deep) { S.deep[which] = false; renderDeep(); }
      updateSendBtn(which);
      // 网络串行时，下一条也必须绑定点击发送时显示的批准方式。
      var prev = S.sendChain || Promise.resolve(), approvalAtSubmit = S.info.approval_mode;
      p = prev.then(function () { return postMessage(sid, body, approvalAtSubmit); });
      S.sendChain = p.then(null, function () { /* 这一句的错在下面报；不拦后面的 */ });
      return p.then(null, function (e) {
        if (S.draftKey[which] !== sentKey && !drafts.has(sentKey)) saveDraft(sentKey, snap);
        else if (S.draftKey[which] === sentKey && !hasContent(which)) {
          restoreDraft(which, snap);
          renderDeep();
        } else {
          keepForReview(sentKey, snap);
          renderRecoveredDrafts();
        }
        if (e && e.status === 400 && images.length) loadCaps();
        throw e;
      });
    }
    return p.then(function () {
      delete S.busy['send-' + which];
      if (deep && S.draftKey[which] === sentKey) { S.deep[which] = false; renderDeep(); }
      updateSendBtn(which);
    }, function (e) {
      delete S.busy['send-' + which];
      updateSendBtn(which);
      // 后端以 400 拒绝（例如模型看不了图）：原话照常显示，输入框里的文字和附件都留着；能力可能变了，重新取一次
      if (e && e.status === 400 && images.length) loadCaps();
      throw e;
    });
  }

  function resetComposerMenus(which) {
    SL.off[which] = false;
    if (HP.which === which) closeHash();
    HP.pending[which] = HP.off[which] = null;
  }

  function clearComposer(which) {
    var c = composerFor(which);
    resetComposerMenus(which);
    if (c.input) { c.input.value = ''; if (which !== 'home') autosize(c.input); }
    clearAttachments(which);
  }

  /** HTTP 收到暂停不等于操作已经退场。只查本次会话的状态，事件流掉线时也能确认。 */
  function stopTask(which, observeOnly) {
    var sid = S.sid;
    if (!sid || S.stopping[sid]) return;
    var path = '/api/sessions/' + encodeURIComponent(sid);
    var body = { op: 'pause', turn_seq: S.view && S.view.turnSeq || undefined };
    S.stopping[sid] = true;
    function refresh() {
      if (sid !== S.sid || !S.view) return;
      renderBanner(S.view);
      renderQueue(S.view);
      updateSendBtn(which);
    }
    function request(method, suffix, body) {
      var ctl = typeof AbortController === 'function' ? new AbortController() : null;
      var timer = ctl && setTimeout(function () { ctl.abort(); }, 8000);
      return api(method, path + suffix, body, ctl && ctl.signal).finally(function () {
        if (timer) clearTimeout(timer);
      });
    }
    function confirm(state, delay) {
      if (S.sid !== sid || !S.view) return;
      if (state && state.stopping) {
        return new Promise(function (resolve) { setTimeout(resolve, delay); }).then(function () {
          if (S.sid === sid) return request('GET', '/status?control=1').then(function (s) {
            return confirm(s, Math.min(1200, delay * 2));
          });
        });
      }
      if (!state || !state.status || S.loading || S.view.compacting || S.view.status !== state.status) {
        return reloadTask(false);
      }
    }
    function reconcile(error) {
      // 网络中断可能发生在服务端受理之前，也可能只丢了回执。先查询，最多重发一次同轮暂停。
      if (sid !== S.sid || !S.view || (error.status && error.status < 500)) throw error;
      return request('GET', '/status?control=1').then(function (state) {
        if (sid !== S.sid || !S.view) return;
        if (!state || !state.status) throw error;
        if (state.stopping || sendMode(state.status, false) !== 'stop') return state;
        if (!body.turn_seq || !state.turn_seq) throw error;
        if (state.turn_seq !== body.turn_seq || S.view.turnSeq !== body.turn_seq) {
          toast('当前轮次已变化，未重复发送停止。', 'info');
          return reloadTask(false).then(function () { return state; });
        }
        return request('POST', '/control', body);
      });
    }
    refresh();
    // 刷新页面或重新打开任务时只等已受理的操作退出，绝不再发一次暂停。
    var ack = observeOnly ? Promise.resolve({ stopping: true }) : request('POST', '/control', body).catch(reconcile);
    return ack.then(function (state) {
      return confirm(state, 120);
    }).catch(function (e) {
      if (sid === S.sid && e && e.status === 409) {
        toast(e.message, 'info');
        return reloadTask(false);
      }
      if (sid === S.sid) throw new Error('未能确认是否已停止，请核实当前状态。' + e.message);
    }).finally(function () {
      delete S.stopping[sid];
      S.sessions.forEach(function (s) { if (s.id === sid) delete s.stopping; });
      refresh();
    });
  }

  /* ---------------- 斜杠指令 ----------------
   * 两个输入框共用：输入框第一个字符是 / ／ 、时在输入框上方弹出菜单（放不下就放下面）。
   * 写名字时按名字筛选；名字后面有空格时是在写参数：只显示那一个指令（批准、主题列出可选项）。
   * Esc 关掉后这一段 / 当普通文字，直到输入框不再以 / 开头。
   */

  var SL = {
    which: null,        // 菜单开在哪个输入框上：home / composer；关着是 null
    parent: null,       // 通过列表进入的子菜单，保留返回前的查询、光标和位置
    query: null,
    list: null,
    rows: [],           // 显示的行 {type: cmd|opt|info, cmd, label, desc, run, current}
    sel: -1,            // 选中的行（只在可选的行之间移动）
    spaced: false,      // 在写参数了
    off: { home: false, composer: false },   // 按过 Esc
    skills: null,       // GET /api/skills 的缓存
    skillsAt: 0,
    skillsLoading: false,
    card: null,         // 小卡片开在哪个输入框上
    resumePick: null  // 已选任务保留到用户确认、另发要求或离开；只在第一次载入时聚焦
  };

  function slashInput(which) { return composerFor(which).input; }

  function slashCtx(which) {
    return { session: which === 'composer' && !!S.sid, status: composerStatus(which), mode: S.mode,
      queueCount: which === 'composer' && S.view ? S.view.queue.length : 0 };
  }

  function slashList(which) {
    return slashCommands(slashCtx(which), SL.skills, S.templates);
  }

  // 技能和模板只影响命令列表。保留已打开的选项节点，避免异步重绘吞掉鼠标松开。
  function refreshSlashCatalog() {
    if (!SL.which || (SL.spaced && SL.rows[0] && SL.rows[0].cmd && SL.rows[0].cmd.pick)) return;
    slashUpdate(SL.which);
  }

  /** 技能列表一分钟内用缓存；回来后刷新命令列表。 */
  function loadSlashSkills() {
    if (SL.skillsLoading || (SL.skills && Date.now() - SL.skillsAt < 60000)) return;
    SL.skillsLoading = true;
    api('GET', '/api/skills').then(function (d) {
      SL.skills = normalizeSkills(d);
      SL.skillsAt = Date.now();
      SL.skillsLoading = false;
      refreshSlashCatalog();
    }, function () { SL.skillsLoading = false; SL.skills = SL.skills || []; SL.skillsAt = Date.now(); });
  }

  /** 批准、主题不带参数时列出的可选项。 */
  function slashOptions(cmd, which) {
    if (cmd.id === 'mode') {
      var cur = S.info.approval_mode || 'auto';
      if (S.info.approval_locked) return [{ type: 'info', label: '公司统一设置为「' + modeOf(cur).label + '」，此处无法更改。' }];
      return MODES.map(function (m) {
        return { type: 'opt', symbol: { manual: 'lock', auto: 'shield', full: 'skill' }[m.id], label: m.label, desc: m.desc, current: m.id === cur, keys: m.id + ' ' + m.label,
          run: function () { return setMode(m.id); } };
      });
    }
    if (cmd.id === 'theme') {
      var T = themeApi();
      if (!T) return [{ type: 'info', label: '主题还没有装好。' }];
      var pref = '';
      try { pref = str(T.pref()); } catch (e) { pref = ''; }
      var list = [{ id: 'auto', name: '跟随系统', desc: '浅色系统用素白，深色系统用墨夜' }].concat(T.list || []);
      return list.map(function (t) {
        return { type: 'opt', symbol: t.id === 'auto' ? 'monitor' : t.dark ? 'contrast' : 'spark', label: str(t.name) || str(t.id), desc: t.desc || (t.id === 'auto' ? '' : (t.dark ? '深色' : '浅色')),
          current: str(t.id) === (pref || 'auto'), keys: str(t.id) + ' ' + str(t.name),
          run: function () { return setTheme(str(t.id), true); } };
      });
    }
    return [];
  }

  // 路径照常作为消息。像指令的拼写错误不应把内容意外发给模型。
  function unknownCommand(p) { return !!p && /^[\w\u3400-\u9fff-]+$/.test(p.name); }
  function unknownHint(p) {
    return unknownCommand(p) ? '当前没有此指令。按 Esc 可保留为普通文字，再回车发送。' : '回车会当普通消息发送';
  }

  /** 输入框内容变了：决定菜单开不开、显示什么。 */
  function slashUpdate(which) {
    var input = slashInput(which);
    if (!input) return;
    var p = parseSlash(input.value);
    if (!p) { SL.off[which] = false; if (SL.which === which) closeSlash(); return; }
    if (SL.off[which]) return;
    if (document.activeElement !== input) return;
    // 文件候选先关闭，避免它清理刚设置的指令无障碍状态。
    if (HP.which === which) closeHash();
    if (SL.card === which) closeSlashCard(false);
    loadSlashSkills();
    var list = slashList(which);
    var rows = [];
    if (!p.spaced) {
      var matches = filterSlash(list, p.name);
      if (!p.name) {
        var rank = function (c) { var i = SLASH_FIRST.indexOf(c.id); return i < 0 ? SLASH_FIRST.length : i; };
        matches.sort(function (a, b) { return rank(a) - rank(b); });
      }
      matches.forEach(function (c) { rows.push({ type: 'cmd', cmd: c }); });
      if (!rows.length) {
        var b = findSlash(SLASH_COMMANDS, p.name);
        rows.push({ type: 'info', label: b ? '现在用不了 /' + b.name + '：' + availText(b, slashCtx(which)) : unknownHint(p) });
      }
    } else {
      var cmd = findSlash(list, p.name);
      if (!cmd) {
        var b2 = findSlash(SLASH_COMMANDS, p.name);
        rows.push({ type: 'info', label: b2 ? '现在用不了 /' + b2.name + '：' + availText(b2, slashCtx(which)) : unknownHint(p) });
      } else if (cmd.pick) {
        var opts = slashOptions(cmd, which);
        var q = p.arg.toLowerCase();
        // 输入参数只筛选可选项。公司锁定等说明始终可见，避免把有效参数显示成不存在。
        var shown = q ? opts.filter(function (o) { return o.type === 'info' || matchScore(q, o.keys) > 0; }) : opts;
        rows.push({ type: 'cmd', cmd: cmd, head: true });
        if (shown.length) rows = rows.concat(shown);
        else rows.push({ type: 'info', label: '没有叫「' + p.arg + '」的' + (cmd.id === 'theme' ? '主题' : '批准方式') });
      } else {
        rows.push({ type: 'cmd', cmd: cmd, head: true });
      }
    }
    // 技能、模板或另一个窗口的设置异步返回时，保留当前高亮的身份，不能按旧下标选错。
    var same = SL.which === which && SL.query === input.value;
    // 原本停在当前选项时跟随另一窗口的更新。否则直接回车会把旧设置写回去。
    var followCurrent = !p.arg && SL.rows[SL.sel] && SL.rows[SL.sel].current;
    var key = same && !followCurrent ? slashKeyOf(SL.rows[SL.sel]) : '';
    var scroll = same && SL.list ? SL.list.scrollTop : 0;
    if (SL.parent && (!p.spaced || !rows[0] || !rows[0].cmd || SL.parent.id !== rows[0].cmd.id)) SL.parent = null;
    SL.spaced = p.spaced;
    SL.query = input.value;
    SL.rows = rows;
    SL.sel = key ? rows.findIndex(function (r) { return slashKeyOf(r) === key; }) : -1;
    if (SL.sel < 0 && !p.arg) SL.sel = rows.findIndex(function (r) { return r.current; });
    if (SL.sel < 0) SL.sel = rows.findIndex(slashSelectable);
    SL.which = which;
    drawSlash();
    if (scroll && SL.list) { SL.list.scrollTop = scroll; selectSlash(SL.sel, true); }
  }

  function availText(c, ctx) {
    if (c.space && ctx && c.space.indexOf(ctx.mode) < 0) return c.space.length === 1 && c.space[0] === 'hspace' ? '请先切换到 Hspace' : '这个模式下不可用';
    if (c.when === 'idle-or-new') return '正在做事时用不了，先 /停止';
    if (c.when !== 'any' && !(ctx && ctx.session)) return '先打开一个对话';
    if (c.when === 'running') return '只在正在做事时能用';
    if (c.when === 'stopped') return '只在停下或出错时能用';
    if (c.when === 'idle') return '正在做事时用不了，先 /停止';
    return '先打开一个对话';
  }

  function slashRowId(i) { return 'slash-opt-' + i; }

  // 仅改变空查询下的显示顺序。命令、可用条件、别名和搜索仍使用同一份注册表。
  var SLASH_FIRST = ['new', 'resume', 'stop', 'continue', 'model', 'mode', 'templates', 'theme', 'compact', 'status'];
  var SLASH_ICONS = {
    'new': 'newChat', resume: 'history', stop: 'stopTask', 'continue': 'playTask', compact: 'summary',
    retry: 'reload', fork: 'branch', rename: 'editText', 'export': 'download', 'delete': 'trash',
    search: 'search', remember: 'memory', memory: 'memory', skills: 'skill', 'save-skill': 'skill',
    'install-skill': 'download', restore: 'undo', file: 'attach', folder: 'folderOpen', templates: 'template',
    mode: 'shield', theme: 'contrast', model: 'cube', status: 'trace', schedule: 'clock',
    kb: 'book', library: 'library', scope: 'scope', deep: 'globe', settings: 'settings', help: 'help',
    skill: 'skill', tpl: 'template'
  };

  function slashSelectable(r) { return r && (r.type === 'opt' || (r.type === 'cmd' && !r.head)); }
  function slashKeyOf(r) {
    if (!slashSelectable(r)) return '';
    return r.cmd ? r.cmd.group + '/' + r.cmd.name : 'opt/' + r.keys;
  }

  // 不重建整棵列表，避免长技能列表在连续按键时闪动、滚动归零或误触悬停。
  function selectSlash(i, reveal) {
    if (!SL.which || !slashSelectable(SL.rows[i])) return;
    var old = $(slashRowId(SL.sel)), el = $(slashRowId(i));
    if (!el) return;
    if (old && old !== el) { old.classList.remove('is-sel'); old.setAttribute('aria-selected', 'false'); }
    SL.sel = i;
    el.classList.add('is-sel');
    el.setAttribute('aria-selected', 'true');
    slashInput(SL.which).setAttribute('aria-activedescendant', el.id);
    if (reveal) {
      var list = el.parentNode;
      var top = el.getBoundingClientRect().top - list.getBoundingClientRect().top;
      if (top < 0) list.scrollTop += Math.floor(top);
      else if (top + el.offsetHeight > list.clientHeight) list.scrollTop += Math.ceil(top + el.offsetHeight - list.clientHeight);
    }
  }

  function slashBack(which) {
    var parent = SL.parent;
    SL.parent = null;
    var query = parseSlash(slashInput(which).value);
    setInput(which, parent ? parent.text : '/' + (query ? query.name : ''));
    slashUpdate(which);
    if (!parent) return;
    var i = SL.rows.findIndex(function (r) { return slashKeyOf(r) === parent.key; });
    var list = SL.list;
    if (list) list.scrollTop = parent.scroll;
    if (i >= 0) selectSlash(i, true);
    slashInput(which).setSelectionRange(parent.start, parent.end);
  }

  function drawSlash() {
    var menu = $('slash-menu');
    var which = SL.which;
    var input = which ? slashInput(which) : null;
    if (!menu || !input) return;
    clear(menu);
    var head = SL.rows[0] && SL.rows[0].head ? SL.rows[0].cmd : null;
    var picker = head && head.pick;
    menu.classList.toggle('is-picker', !!picker);
    menu.classList.toggle('is-approval', !!picker && head.id === 'mode');
    menu.setAttribute('aria-label', picker ? head.name + '选项' : '指令');
    if (picker) {
      menu.appendChild(h('div', { class: 'slash-back', role: 'option', 'aria-selected': 'false',
        'aria-label': '返回指令列表', title: '返回指令列表', on: {
          mousedown: function (e) { e.preventDefault(); },
          click: function () { slashBack(which); }
        } }, icon('back', 16), h('span', { text: head.name }), h('span', { class: 'slash-back-tip', text: '返回指令' })));
    }
    var list = SL.list = h('div', { id: 'slash-list', role: 'presentation' });
    var lastGroup = null;
    var GROUP = { skill: '技能', tpl: '提示词模板 · 先预览，不自动发送' };
    SL.rows.forEach(function (r, i) {
      if (picker && r.head) return;
      if (r.type === 'cmd' && !r.head && r.cmd.group !== lastGroup) {
        lastGroup = r.cmd.group;
        if (GROUP[lastGroup]) list.appendChild(h('div', { class: 'slash-group', role: 'presentation', text: GROUP[lastGroup] }));
      }
      list.appendChild(slashRow(r, i));
    });
    menu.appendChild(list);
    if (head && !picker) {
      menu.appendChild(h('div', { class: 'slash-foot', role: 'presentation',
        text: head.group === 'skill' ? '写上要求（也可以不写），回车发送' : head.argNeed ? '写好' + head.arg.replace(/[<>]/g, '') + '后回车' : '回车执行' }));
    }
    menu.hidden = false;
    input.setAttribute('aria-controls', menu.id);
    input.setAttribute('aria-expanded', 'true');
    input.removeAttribute('aria-activedescendant');
    placeSlash(menu, which);
  }

  function slashRow(r, i) {
    var selectable = slashSelectable(r);
    var attrs = { class: 'slash-item slash-' + r.type + (r.head ? ' is-head' : '') + (r.current ? ' is-current' : ''),
      id: slashRowId(i), role: 'option', 'aria-selected': 'false' };
    if (!selectable) attrs['aria-disabled'] = 'true';
    if (r.current) attrs['aria-current'] = 'true';
    if (r.cmd) {
      attrs.dataset = { command: r.cmd.id };
      attrs.title = '/' + r.cmd.name + (r.cmd.arg ? ' ' + r.cmd.arg : '') + ' · ' + r.cmd.desc;
      if (r.cmd.pick) {
        attrs['aria-keyshortcuts'] = 'ArrowRight Enter';
        attrs['aria-label'] = r.cmd.name + '，' + r.cmd.desc + '，按右方向键展开';
      }
    }
    attrs.on = {
      mousedown: function (e) { e.preventDefault(); },
      click: function () {
        if (selectable && SL.which && SL.rows[i] === r) { selectSlash(i, false); return slashConfirm(SL.which, false); }
      },
      mousemove: function () { if (selectable && SL.sel !== i && SL.rows[i] === r) selectSlash(i, false); }
    };
    var el = h('div', attrs);
    if (r.type === 'info') {
      el.appendChild(icon('info', 17));
      el.appendChild(h('span', { class: 'slash-desc', text: r.label }));
      return el;
    }
    if (r.type === 'opt') {
      el.appendChild(icon(r.symbol || 'contrast', 18));
      el.appendChild(h('span', { class: 'slash-name', text: r.label }));
      el.appendChild(h('span', { class: 'slash-desc', text: r.desc }));
      if (r.current) el.appendChild(h('span', { class: 'slash-check', title: '当前', 'aria-label': '当前' }, icon('check', 16)));
      return el;
    }
    var c = r.cmd;
    el.appendChild(icon(SLASH_ICONS[c.id] || 'command', 18));
    el.appendChild(h('span', { class: 'slash-name' },
      h('span', { class: 'slash-cmd', text: c.group === 'tpl' ? c.name : '/' + c.name })));
    el.appendChild(h('span', { class: 'slash-desc', text: r.head && c.arg ? c.arg : c.desc }));
    el.appendChild(h('span', { class: 'slash-tail' },
      c.alias ? h('span', { class: 'slash-alias', text: '/' + c.alias }) : null,
      c.pick ? h('span', { class: 'slash-next', 'aria-hidden': 'true' }, icon('chevron', 14)) : null));
    return el;
  }


  /** 指令列表优先贴着输入框上方。卡片和文件引用继续使用各自原有的宽度与避让规则。 */
  function placeSlash(el, which) {
    var input = slashInput(which);
    var box = input && input.closest ? input.closest('.composer') || input : input;
    if (!box) return;
    var r = box.getBoundingClientRect();
    var vw = window.innerWidth || 1200, vh = window.innerHeight || 800;
    var palette = el.id === 'slash-menu';
    var w = Math.min(Math.max(r.width, 280), vw - 16, palette ? 566 : vw);
    el.style.width = w + 'px';
    el.style.left = Math.max(8, Math.min(r.left, vw - w - 8)) + 'px';
    var above = r.top - 8 - 6, below = vh - r.bottom - 8 - 6;
    if (palette) {
      var list = SL.list, picker = el.classList.contains('is-picker');
      el.classList.toggle('is-narrow', w < 462);
      // 附件占满窄窗时，菜单可临时盖在附件上方。输入光标、发送按钮与附件列表均不移位。
      var anchor = r.top, margin = 8;
      var files = composerFor(which).files;
      if (files && !files.hidden && files.querySelector('.att-summary')) {
        var notices = $('toasts');
        var editTop = input.getBoundingClientRect().top;
        if (notices && notices.childElementCount) {
          var note = notices.getBoundingClientRect(), left = el.getBoundingClientRect().left;
          if (note.left < left + w && note.right > left && editTop - note.bottom >= 190) {
            margin = Math.max(margin, Math.ceil(note.bottom) + 6);
          }
        }
        above = anchor - 8 - margin;
        if (Math.max(above, below) < (picker ? 374 : 210) && editTop - 8 - margin > Math.max(above, below)) {
          anchor = editTop;
          above = anchor - 8 - margin;
        }
      }
      var up = above >= 142 || above >= below;
      // 批准说明会随窗口换行。优先在上方完整展示，放不下才利用下方的额外空间。
      if (picker && list && below > above) {
        el.style.maxHeight = '374px';
        var needed = el.offsetHeight + list.scrollHeight - list.clientHeight;
        up = Math.floor(above) >= Math.min(374, needed);
      }
      var height = Math.max(1, Math.min(374, Math.floor(up ? above : below)));
      el.style.maxHeight = height + 'px';
      // 初次打开时显示整数行，避免在最后一项的字中间截断。
      if (list && (!SL.spaced || picker) && list.scrollHeight > list.clientHeight) {
        var children = list.children;
        var used = 0;
        for (var i = 0; i < children.length; i++) {
          var end = children[i].offsetTop + children[i].offsetHeight - list.offsetTop;
          if (end > list.clientHeight) break;
          if (children[i].classList.contains('slash-item')) used = end;
        }
        if (used) el.style.maxHeight = (height - list.clientHeight + used) + 'px';
      }
      el.style.top = Math.max(8, Math.min(vh - el.offsetHeight - 8, up ? anchor - 8 - el.offsetHeight : r.bottom + 8)) + 'px';
      selectSlash(SL.sel, true);
      return;
    }
    var room = Math.max(above, below);
    el.style.maxHeight = Math.max(120, Math.min(room, 420)) + 'px';
    var mh = el.offsetHeight;
    if (above >= mh || above >= below) el.style.top = Math.max(8, r.top - 6 - mh) + 'px';
    else el.style.top = (r.bottom + 6) + 'px';
  }

  function closeSlash() {
    var menu = $('slash-menu');
    var which = SL.which;
    SL.which = null;
    SL.parent = null;
    SL.query = null;
    SL.list = null;
    var prior = SL.prior;
    if (prior && prior.which === which) {
      SL.prior = null;
      var field = slashInput(which);
      if (field && prior.key === S.draftKey[which]) {
        var extra = field.value && !parseSlash(field.value) ? '\n' + field.value : '';
        field.value = prior.text + extra;
        if (!extra) field.setSelectionRange(prior.start, prior.end);
        SL.off[which] = false;
        if (which !== 'home') autosize(field);
        updateSendBtn(which);
      }
    }
    SL.rows = [];
    SL.sel = -1;
    if (menu && !menu.hidden) { menu.hidden = true; clear(menu); }
    var input = which ? slashInput(which) : null;
    if (input) { input.setAttribute('aria-expanded', 'false'); input.removeAttribute('aria-activedescendant'); }
  }

  /** 输入框上的按键。返回 true 表示菜单处理了。 */
  function slashKey(which, e) {
    if (e.isComposing || e.keyCode === 229) return false;     // 输入法正在组字：回车、Tab、上下键都归输入法
    if (SL.card === which && e.key === 'Escape') { closeSlashCard(true); e.preventDefault(); e.stopPropagation(); return true; }
    if (SL.which !== which) return false;
    var k = e.key, input = slashInput(which);
    var atEnd = input.selectionStart === input.value.length && input.selectionEnd === input.selectionStart;
    var plain = !(e.ctrlKey || e.metaKey || e.altKey || e.shiftKey);
    var row = SL.rows[SL.sel];
    if (k === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      if (SL.parent) { slashBack(which); return true; }
      SL.off[which] = true;
      closeSlash();
      return true;
    }
    if (plain && atEnd && k === 'ArrowRight' && row && row.cmd && row.cmd.pick && !row.head) {
      e.preventDefault();
      slashConfirm(which, false);
      return true;
    }
    var head = SL.rows[0];
    if (plain && atEnd && k === 'ArrowLeft' && head && head.head && head.cmd.pick && !parseSlash(input.value).arg) {
      e.preventDefault();
      slashBack(which);
      return true;
    }
    var edge = (k === 'Home' || k === 'End') && (!SL.spaced || SL.rows.some(function (r) { return r.type === 'opt'; }));
    if (plain && (k === 'ArrowDown' || k === 'ArrowUp' || edge)) {
      var idx = [];
      SL.rows.forEach(function (r, i) { if (slashSelectable(r)) idx.push(i); });
      if (!idx.length) return false;
      e.preventDefault();
      var at = idx.indexOf(SL.sel);
      if (edge) at = k === 'Home' ? 0 : idx.length - 1;
      else if (at < 0) at = k === 'ArrowDown' ? 0 : idx.length - 1;
      else at = (at + (k === 'ArrowDown' ? 1 : idx.length - 1)) % idx.length;
      selectSlash(idx[at], true);
      return true;
    }
    if ((k === 'Enter' && !e.shiftKey) || (k === 'Tab' && !e.shiftKey)) {
      if (SL.sel < 0) {
        if (k === 'Tab') { e.preventDefault(); return true; }
        return false;     // 没有可选的行：回车照常走发送（未知指令当普通消息、带参数的指令在那里执行）
      }
      e.preventDefault();
      var res = slashConfirm(which, k === 'Tab');
      if (res && typeof res.then === 'function') res.then(null, report);
      return true;
    }
    return false;
  }

  /** 确认选中的一行。 */
  function slashConfirm(which, byTab) {
    var r = SL.rows[SL.sel];
    var input = slashInput(which);
    if (!r || !input) return;
    if (r.type === 'opt') {
      if (byTab && SL.rows[0] && SL.rows[0].cmd) {
        setInput(which, '/' + SL.rows[0].cmd.name + ' ' + r.label);
        slashUpdate(which);
        return;
      }
      setInput(which, '');
      closeSlash();
      return r.run();
    }
    if (r.type !== 'cmd') return;
    var c = r.cmd;
    var fill = slashFill(c);
    if (c.pick) {
      SL.parent = { id: c.id, text: input.value, key: slashKeyOf(r), scroll: SL.list.scrollTop,
        start: input.selectionStart, end: input.selectionEnd };
    }
    if (fill == null) {
      // 不带参数的指令：Tab 只补全名字，回车立即执行
      if (byTab) { setInput(which, '/' + c.name); slashUpdate(which); return; }
      setInput(which, '');
      closeSlash();
      return runSlash(which, c, '');
    }
    if (c.group === 'tpl') { setInput(which, ''); closeSlash(); return useTemplate(which, c.tpl || { title: c.name, prompt: c.prompt }); }
    setInput(which, fill);
    slashUpdate(which);
  }

  function setInput(which, text) {
    var input = slashInput(which);
    if (!input) return;
    resetComposerMenus(which);
    input.value = text;
    try { input.focus(); input.setSelectionRange(text.length, text.length); } catch (e) { /* 忽略 */ }
    if (which !== 'home') autosize(input);
    updateSendBtn(which);
  }

  /** 发送前：输入框里是指令就执行。返回 假 = 不是指令，照常发送；真或 Promise = 已处理。 */
  function slashSubmit(which) {
    var input = slashInput(which);
    if (!input || SL.off[which]) return false;
    var r = resolveSlash(input.value, slashList(which));
    if (!r) return false;
    if (r.kind === 'unknown') {
      var parsed = parseSlash(input.value);
      if (!unknownCommand(parsed)) return false;
      input.focus();
      slashUpdate(which);
      if (SL.sel < 0) toast(unknownHint(parsed), 'info');
      else toast('请先选中指令，或按 Esc 保留为普通文字。', 'info');
      return true;
    }
    if (r.kind === 'unavailable') { toast('现在用不了 /' + r.cmd.name + '：' + availText(r.cmd, slashCtx(which)) + '。', 'info'); return true; }
    if (r.kind === 'need-arg') {
      toast('/' + r.cmd.name + ' 后面要写' + r.cmd.arg.replace(/[<>]/g, '') + '。', 'info');
      setInput(which, '/' + r.cmd.name + ' ');
      slashUpdate(which);
      return true;
    }
    var c = r.cmd;
    if (c.group === 'tpl') { setInput(which, ''); closeSlash(); useTemplate(which, c.tpl || { title: c.name, prompt: c.prompt }); return true; }
    if (c.pick && !r.arg) { setInput(which, '/' + c.name + ' '); SL.off[which] = false; slashUpdate(which); return true; }
    var before = input.value;
    if (c.group !== 'skill') { setInput(which, ''); closeSlash(); }
    var p = runSlash(which, c, r.arg);
    if (p && typeof p.then === 'function' && c.group !== 'skill') {
      // 没做成（比如后端是旧版本）：把刚才写的放回输入框，免得重打
      return p.then(null, function (e) {
        var i = slashInput(which);
        if (i && !i.value) setInput(which, before);
        throw e;
      });
    }
    return p && p.then ? p : true;
  }

  /** "+"菜单里的"指令…"：在输入框里放一个 / 并打开菜单。 */
  function openSlashFromButton(which) {
    var input = slashInput(which);
    if (!input) return;
    SL.off[which] = false;
    var v = input.value;
    if (!parseSlash(v)) {
      if (v) SL.prior = { which: which, key: S.draftKey[which], text: v, start: input.selectionStart, end: input.selectionEnd };
      setInput(which, '/');
    } else setInput(which, v);
    slashUpdate(which);
  }

  /** 缺少新接口（后端还是旧版本）时的说法。 */
  function needBackend(e, what) {
    if (e && (e.missing || e.status === 404 && /没有这个接口/.test(e.message || ''))) {
      return new Error(what + '需要更新后端。请把 Agent 程序更新到新版，重新运行启动脚本后再试。');
    }
    return e;
  }

  /** 执行一个指令。 */
  function runSlash(which, c, arg) {
    if (c.group === 'skill') return send(which, { text: arg, skill: c.skill });
    if (c.group === 'tpl') { return useTemplate(which, c.tpl || { title: c.name, prompt: c.prompt }); }
    switch (c.id) {
      case 'new': go('#/new'); return;
      case 'stop': return stopTask(which);
      case 'resume': return findResumable(which);
      case 'continue': return control('resume');
      case 'compact': return compactSession(arg);
      case 'rename': return renameSession(arg);
      case 'export': return exportTask();
      case 'delete': return deleteTask();
      case 'search': return slashSearch(arg);
      case 'remember': return rememberNow(arg);
      case 'memory': case 'skills': case 'schedule': case 'kb': case 'settings': go('#/' + c.id); return;
      case 'library': go('#/kb'); return;
      case 'deep': return send(which, { text: arg, deep: true });
      case 'scope': return slashScope(which, arg);
      case 'install-skill':
        // 到技能页，把来源填进"安装技能"那一栏并直接看（Hermes 的 /skills install 也是在对话里打一句就装）
        S.skillSrc = str(arg).trim();
        if (location.hash === '#/skills') renderPage('skills'); else go('#/skills');
        return;
      case 'save-skill':
        if (!S.sid) return;
        return postMessage(S.sid, { text: '把这次的做法存成技能' });
      case 'file': return pickFiles(which);
      case 'templates': return browseTemplates(which, { q: str(arg).trim() });
      case 'folder': return connectFolder();
      case 'mode': {
        var m = matchMode(MODES, arg);
        if (!m) { toast('没有「' + arg + '」这种批准方式。可选：每步都问、自动、全放行。', 'info'); return; }
        return setMode(m.id);
      }
      case 'theme': {
        var T = themeApi();
        if (!T) { toast('主题还没有装好。', 'info'); return; }
        var id = matchTheme(T.list, arg);
        if (!id) { toast('没有叫「' + arg + '」的主题。打 /主题 看全部。', 'info'); return; }
        return setTheme(id, true);
      }
      case 'status': return showStatus(which);
      case 'restore': return showVersions(which, arg);
      case 'model': return showModels(which, arg);
      case 'retry': if (!S.sid) return; return forkFrom(S.sid, null, true);
      case 'fork': if (!S.sid) return; return forkFrom(S.sid, null, false);
      case 'help': return showHelp(which);
    }
  }

  // 用当前卡片的占位元素绑定异步响应。按 Esc、编辑草稿、换页或打开另一张卡后，旧响应失效。
  function pendingSlashCard(which, title, note) {
    var route = location.hash;
    var placeholder = h('p', { class: 'muted small', role: 'status', text: note });
    openSlashCard(which, title, placeholder);
    return function () {
      if (!placeholder.isConnected) return false;
      closeSlashCard(false);
      return location.hash === route;
    };
  }

  function findResumable(which) {
    var current = pendingSlashCard(which, '找回任务', '正在查找可以继续的任务…');
    return api('GET', '/api/sessions?recoverable=1').then(function (tasks) {
      if (!current()) return;
      function select(task) {
        closeSlashCard(false);
        SL.resumePick = { sid: task.id, focus: true, handoffSeq: task.handoff_seq || null };
        go(taskHref(task.id, task.mode));
      }
      if (!tasks.length) { toast('没有可以继续的任务。', 'info'); return; }
      if (tasks.length === 1) { select(tasks[0]); return; }
      var list = h('div', { class: 'slash-card-body' });
      tasks.forEach(function (task) {
        var folder = S.workspaces.find(function (w) { return w.id === task.workspace_id; });
        var mode = findModeById(S.modes, sessionMode(task));
        var detail = [folder && folder.name, mode && mode.name, task.handoff_seq ? '等你处理网页' : statusText(task.status, task.meta), formatTime(task.updated)];
        if (task.queue_count) detail.push(task.queue_count + ' 条排队');
        list.appendChild(h('button', { class: 'menu-item', type: 'button', on: { click: function () { select(task); } } },
          h('span', { class: 'mi-label', text: task.title || '未命名对话' }),
          h('span', { class: 'mi-desc', text: detail.filter(Boolean).join(' · ') })));
      });
      openSlashCard(which, '选择要继续的任务', list);
      list.querySelector('button').focus();
    }, function (e) { if (current()) throw e; });
  }

  /** /范围：不带参数时弹出勾选菜单；带资料库名（或"全部"）时直接设好。对话里改的是这个对话，新对话页改的是下一个对话。 */
  function slashScope(which, arg) {
    var target = which === 'composer' && S.sid ? 'session' : 'home';
    return loadLibraries().then(function (libs) {
      if (S.libsMissing) { toast('程序还没有资料库功能。', 'info'); return; }
      if (!libs.length) { toast('还没有资料库。先在知识库里加一个。', 'info', { label: '去知识库', run: function () { go('#/kb'); } }); return; }
      if (!arg) {
        var anchor = target === 'home' ? (document.querySelector('#home-kb .scope-btn') || composerFor(which).input) : composerFor(which).input;
        openScopeMenu(anchor, target);
        return;
      }
      var ids = matchLibraries(libs, arg);
      if (!ids) { toast('没有叫「' + arg + '」的资料库。有：' + libs.map(function (l) { return l.name; }).join('、') + '。', 'info'); return; }
      if (target === 'session' && S.view) {
        var sid = S.view.sid;
        // 老后端：只发 libraries（和原来一样）；新后端走 setScope（标签、文件保留）
        if (!scopeV2()) {
          return api('PATCH', '/api/sessions/' + encodeURIComponent(sid), { libraries: ids }).then(function () {
            S.scopeEdits = (S.scopeEdits || 0) + 1;
            if (S.view && S.view.sid === sid) S.view.libraries = ids;
            toast('这个对话接下来查：' + scopeText(libs, ids) + '。', 'info');
          });
        }
        var cur = getScope('composer'); cur.libraries = ids;
        return setScope('composer', cur);
      }
      var hc = getScope('home'); hc.libraries = ids;
      setScope('home', hc);
      toast('下一个对话查：' + scopeLabel(scopeLibs(), getScope('home'), S.docNames) + '。', 'info');
    });
  }

  function compactSession(focus) {
    if (!S.sid) return;
    var sid = S.sid;
    var body = { op: 'compact' };
    if (focus) body.focus = focus;
    return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/control', body).then(function (r) {
      if (r && r.ok === false) throw new Error(r.error ? str(r.error) : '这次没有整理成。');
      var words = compactText(r);
      if (words) toast(words, 'info');
      // 事件推送偶尔比这个返回晚一点：先把那一行显示出来
      if (S.sid === sid && S.view) {
        if (r && r.started && !S.view.compacting) { S.view.compacting = true; S.view.compactSince = Date.now() / 1000; rerender(); }
        else if (r && r.queued && !S.view.compactQueued && !S.view.compacting) { S.view.compactQueued = true; rerender(); }
      }
    }, function (e) {
      if (e && e.status === 409) throw new Error(/交还/.test(e.message || '') ? str(e.message) : '已经在整理了，稍等一下。');
      if (e && e.status === 400 && /op 只能是/.test(e.message || '')) e.missing = true;
      throw needBackend(e, '整理');
    });
  }

  function renameSession(title) {
    if (!S.sid) return;
    var t = str(title).replace(/\s+/g, ' ').trim();
    if (!t) { toast('写上新标题。', 'info'); return; }
    if (t.length > 60) { toast('标题最多 60 个字，现在是 ' + t.length + ' 个。', 'info'); return; }
    var sid = S.sid;
    return api('PATCH', '/api/sessions/' + encodeURIComponent(sid), { title: t }).then(function (s) {
      var nt = s && s.title ? str(s.title) : t;
      S.sessions.forEach(function (x) { if (x.id === sid) x.title = nt; });
      if (S.view && S.sid === sid) { S.view.title = nt; renderTask(); }
      renderTaskList();
      toast('标题改成了「' + nt + '」。', 'info');
    }, function (e) { throw needBackend(e, '改名'); });
  }

  function slashSearch(q) {
    var input = $('task-search');
    if (!input) return;
    focusSearch();
    input.value = q;
    onSearchInput();
  }

  /** /记住：直接加一条到"关于我"，不经过模型。成功后的提示带撤销。 */
  function rememberNow(text) {
    var t = str(text).trim();
    if (!t) { toast('写上要记住的内容。', 'info'); return; }
    return api('POST', '/api/memories', { text: t, target: 'user', workspace_id: null }).then(function (r) {
      var lid = r && r.log_id != null ? r.log_id : null;
      var msg = '记住了：' + clip(t, 40);
      if (lid == null) { toast(msg, 'info'); return; }
      toast(msg, 'info', { label: '撤销', run: function () {
        return undoMemory(lid, function (ok) {
          if (ok === true) toast('已撤销。', 'info');
          else if (ok === false) toast((S.memUndo[str(lid)] || {}).msg || '撤销没有成功。');
        });
      } });
    });
  }

  /* ---------- 主题：主题同事提供 window.CATheme；这里只负责切换和存到后端 ---------- */

  function themeApi() {
    var T = window.CATheme;
    return T && typeof T.set === 'function' && Array.isArray(T.list) ? T : null;
  }

  /** 换主题：本地立即生效，再存到后端设置 ui.theme（失败不报错）。设置页"外观"也用它。 */
  function setTheme(id, say) {
    var T = themeApi();
    if (!T) { toast('主题还没有装好。', 'info'); return false; }
    T.set(id);
    api('POST', '/api/settings', { ui: { theme: id } }).then(null, function () { /* 本地已经生效 */ });
    if (say) {
      var name = id === 'auto' ? '跟随系统' : id;
      T.list.forEach(function (t) { if (t && t.id === id) name = str(t.name) || id; });
      toast('主题换成了「' + name + '」。', 'info');
    }
    return true;
  }

  /** 启动时：后端设置里的 ui.theme 和本地不同，以后端为准（换个浏览器打开还是同一个主题）。 */
  function syncTheme() {
    var T = themeApi();
    api('GET', '/api/settings').then(function (d) {
      var cfg = d && d.config ? d.config : d;
      applyBackground(cfg && cfg.ui && cfg.ui.background);       // 版本 24：背景照片也跟着设置走
      S.browserView = cfg && cfg.browser && cfg.browser.view === 'own' ? 'own' : '';   // 版本 30：用你自己的 Chrome 时不开右边面板
      if (!T) return;
      var id = cfg && cfg.ui && typeof cfg.ui.theme === 'string' ? cfg.ui.theme : '';
      var cur = '';
      try { cur = str(T.pref()); } catch (e) { cur = ''; }
      if (id && id !== cur) T.set(id);
    }, function () { /* 旧后端或出错：用本地的 */ });
  }

  /* ---------- 小卡片：/状态、/帮助。就地浮在输入框上方，不写进对话记录 ---------- */

  // 列表展开成 /模型、/resume 或帮助卡片后仍可用方向键选择。Enter 由原生按钮执行。
  function moveSlashCard(e) {
    if (!SL.card || SL.which || e.defaultPrevented || e.isComposing || e.keyCode === 229 ||
        e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return false;
    var card = $('slash-card'), input = slashInput(SL.card);
    var fromInput = e.target === input;
    if (!card || card.hidden || !(fromInput ? !input.value : card.contains(e.target))) return false;
    var key = e.key;
    if (key !== 'ArrowDown' && key !== 'ArrowUp' && !(key === 'Tab' && fromInput)) return false;
    var items = Array.from(card.querySelectorAll('button:enabled')).filter(function (b) {
      return !b.closest('.slash-card-head') && b.getClientRects().length;
    });
    if (!items.length) return false;
    var i = items.indexOf(e.target);
    var next = key === 'ArrowUp' ? (i <= 0 ? items.length - 1 : i - 1) : (i + 1) % items.length;
    e.preventDefault();
    items[next].focus();
    return true;
  }


  function openSlashCard(which, title, body) {
    var card = $('slash-card');
    if (!card) return;
    closeSlash();
    clear(card);
    card.setAttribute('aria-label', title);
    card.appendChild(h('div', { class: 'slash-card-head' },
      h('span', { class: 'slash-card-title', text: title }),
      h('button', { class: 'toast-x', type: 'button', 'aria-label': '关闭', text: '×', on: { click: function () { closeSlashCard(true); } } })));
    card.appendChild(body);
    card.hidden = false;
    SL.card = which;
    placeSlash(card, which);
    if (SL.cardObserver) SL.cardObserver.disconnect();
    if (typeof ResizeObserver === 'function') {
      SL.cardObserver = new ResizeObserver(function () { if (SL.card && !card.hidden) placeSlash(card, SL.card); });
      SL.cardObserver.observe(card);
    }
  }

  function closeSlashCard(focusBack) {
    var card = $('slash-card');
    if (!card || card.hidden) return false;
    var which = SL.card;
    if (SL.cardObserver) { SL.cardObserver.disconnect(); SL.cardObserver = null; }
    card.hidden = true;
    clear(card);
    SL.card = null;
    if (focusBack && which) { var i = slashInput(which); if (i) try { i.focus(); } catch (e) { /* 忽略 */ } }
    return true;
  }

  function showStatus(which) {
    var current = pendingSlashCard(which, '状态', '正在读取当前状态…');
    var sid = which === 'composer' ? S.sid : null;
    var model = '';
    (S.info.endpoints || []).some(function (e) { if (e && e.model) { model = str(e.model); return true; } return false; });
    var stP = sid
      ? api('GET', '/api/sessions/' + encodeURIComponent(sid) + '/status').then(null, function (e) {
        if (e && (e.missing || e.status === 404)) return { missingStatus: true };
        throw e;
      })
      : api('GET', apiUrl('/api/memories', { workspace: S.wsId })).then(function (d) {
        var m = normalizeMemories(d, S.wsId);
        return { memory: { user: m.usage && m.usage.user, workspace: m.usage && m.usage.workspace } };
      }, function () { return {}; });
    var infoP = api('GET', '/api/state').then(null, function () { return S.info; });
    var capsP = loadCaps().then(null, function () { return S.caps; });
    return Promise.all([stP, infoP, capsP]).then(function (res) {
      if (!current()) return;
      var st = res[0] || {}, info = Object.assign({}, res[1] || {});
      if (!info.model) info.model = model;
      if (!sid) {
        delete st.context; delete st.steps;
        st.window = info.window;
        info.model = (endpointRows(info)[0] || {}).model || info.model;
      }
      var rows = statusRows(st, info, function (id) { return modeOf(id).label; }, S.mode);
      var body = h('dl', { class: 'slash-stat' });
      rows.forEach(function (r) {
        body.appendChild(h('dt', { text: r.label }));
        if (r.toolset) { body.appendChild(h('dd', {}, toolsetDetails(r))); return; }
        body.appendChild(h('dd', { class: (r.mono ? 'num' : '') + (r.note ? ' muted' : '') }, r.value,
          r.hint ? h('span', { class: 'stat-hint', text: r.hint }) : null));
      });
      var wrap = h('div', {}, body);
      var feats = featureLines(S.caps);
      if (feats.length) {
        wrap.appendChild(h('div', { class: 'slash-sub', text: '能做的事' }));
        var fdl = h('dl', { class: 'slash-stat feat-stat' });
        feats.forEach(function (f) {
          fdl.appendChild(h('dt', { text: f.name }));
          fdl.appendChild(h('dd', { class: f.ok ? 'is-ok' : 'is-off' },
            h('span', { class: 'feat-mark' + (f.ok ? ' is-ok' : ' is-off'), 'aria-hidden': 'true' }, icon(f.ok ? 'check' : 'x', 12)),
            h('span', { class: 'feat-text' },
              h('span', { class: f.ok ? 'feat-okword' : 'feat-reason', text: f.ok ? '可以用' + (f.via ? '（' + f.via + '）' : '') : f.text }),
              f.ok && f.unknown ? h('span', { class: 'feat-fallback', text: '模型能力还没确认，先按能用处理' }) : null,
              !f.ok && f.fallback ? h('span', { class: 'feat-fallback', text: f.fallback }) : null)));
        });
        wrap.appendChild(fdl);
      }
      if (st.last_route) wrap.appendChild(h('p', { class: 'slash-card-note', text: '上次请求记录实际选择的服务和请求模型 ID。上下文用量和输出预留按当前默认服务估算，下一次看图或切换服务时可能变化。' }));
      if (st.missingStatus) wrap.appendChild(h('p', { class: 'slash-card-note', text: '这个对话的上下文和步数需要更新后端才能看到。' }));
      else if (!sid) wrap.appendChild(h('p', { class: 'slash-card-note', text: '打开一个对话后再看，会多出上下文和步数。' }));
      openSlashCard(which, '状态', wrap);
    }, function (e) { if (current()) throw e; });
  }

  /** /模型：现在配了哪几个模型，哪个排在前面（优先用）；点一个把它排到最前。带名字时直接换。 */
  /** "添加模型"时可以选的几家（版本 25）。地址是各家公开的 OpenAI 兼容接口，填进去以后还能改，以那一家的文档为准。
   *  kind：vllm 的会带上 vLLM 的私有参数（思考开关），别家不带；key：要不要密钥。写成函数是因为导出在文件中段（见 settingsGroups）。 */
  function modelPresets() {
    return [
      { id: 'self', name: '自己部署的（vLLM 等）', base_url: '', kind: 'vllm', key: false, ph: 'http://内网地址:8000/v1', hint: '公司或自己机器上的模型服务，填它的地址。' },
      { id: 'ollama', name: 'Ollama（这台电脑）', base_url: 'http://127.0.0.1:11434/v1', kind: 'openai', key: false, hint: 'Ollama 默认只开很小的上下文（几千），做事不够用：先在 Ollama 里把上下文调到 32K 以上。' },
      { id: 'lmstudio', name: 'LM Studio（这台电脑）', base_url: 'http://127.0.0.1:1234/v1', kind: 'openai', key: false, hint: '先在 LM Studio 里装载模型并打开本地服务。' },
      { id: 'openai', name: 'OpenAI', base_url: 'https://api.openai.com/v1', kind: 'openai', key: true, hint: '' },
      { id: 'deepseek', name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', kind: 'openai', key: true, hint: '' },
      { id: 'qwen', name: '通义千问（阿里云百炼）', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', kind: 'openai', key: true, hint: '国际站是 dashscope-intl.aliyuncs.com；新开的业务空间用控制台里给的地址。' },
      { id: 'kimi', name: 'Kimi（Moonshot）', base_url: 'https://api.moonshot.ai/v1', kind: 'openai', key: true, hint: '国内站是 api.moonshot.cn。' },
      { id: 'openrouter', name: 'OpenRouter', base_url: 'https://openrouter.ai/api/v1', kind: 'openai', key: true, hint: '一个密钥能用很多家的模型。' },
      { id: 'other', name: '其他（OpenAI 兼容接口）', base_url: '', kind: 'openai', key: true, ph: 'https://…/v1', hint: '只要是 OpenAI 兼容的接口都行，地址一般以 /v1 结尾。' }
    ];
  }

  /** 这个地址是不是这台电脑或内网里的（127.x、10.x、172.16–31.x、192.168.x、100.64–127.x 这段 Tailscale 用的、localhost、.local、没有点的主机名）。
   *  内网的不走系统代理，也不用提醒"内容会发到外面"。认不出来的当作外面的。 */
  function isPrivateUrl(url) {
    var m = /^https?:\/\/(\[[^\]]+\]|[^/:?#]+)/i.exec(str(url).trim());
    if (!m) return false;
    var host = m[1].toLowerCase();
    if (host === 'localhost' || host === '[::1]' || /\.local$/.test(host) || /\.lan$/.test(host)) return true;
    var ip = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
    if (ip) {
      var a = Number(ip[1]), b = Number(ip[2]);
      return a === 127 || a === 10 || (a === 192 && b === 168) || (a === 172 && b >= 16 && b <= 31) || (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254);
    }
    return host.indexOf('.') < 0 && host.charAt(0) !== '[';
  }

  /** "添加模型"那张表填好以后，变成一条要存的模型服务。没填名字的用那一家的名字；内网还是外面按地址定。填得不全返回 { error }。 */
  function newEndpoint(form, preset) {
    form = form || {}; preset = preset || {};
    var url = str(form.base_url).trim().replace(/\/+$/, ''), model = str(form.model).trim();
    if (!/^https?:\/\/[^/\s]+/i.test(url)) return { error: '地址要以 http:// 或 https:// 开头，一般以 /v1 结尾。' };
    if (!model) return { error: '还没选模型：点"读取模型列表"挑一个，或者自己填模型名。' };
    var name = str(form.name).trim() || str(preset.name).replace(/（.*$/, '') || url;
    return { endpoint: { name: name, base_url: url, model: model, api_key: str(form.api_key), internal: isPrivateUrl(url), kind: preset.kind === 'vllm' ? 'vllm' : 'openai' } };
  }

  /** 设置里"模型"那一节保存时要发的 endpoints（版本 23）。只留填了地址的；没改的字段（context_window、caps、kind…）原样带着；
   *  模型名换了的话，给原来那个模型手写的 context_window 和 caps 不带过去；编辑用的临时字段（_ 开头）不发。 */
  function endpointsToSave(eps) {
    return (Array.isArray(eps) ? eps : []).filter(function (e) { return e && str(e.base_url).trim(); }).map(function (e) {
      var o = {}, orig = e._orig && typeof e._orig === 'object' ? e._orig : {};
      Object.keys(orig).forEach(function (k) { if (k.charAt(0) !== '_') o[k] = orig[k]; });
      var model = str(e.model).trim();
      var changed = !!(str(orig.model) && str(orig.model) !== model) ||
        !!(orig.base_url && str(orig.base_url).replace(/\/+$/, '') !== str(e.base_url).trim().replace(/\/+$/, ''));
      if (changed) { delete o.context_window; delete o.max_output; delete o.max_images; delete o.image_tokens; delete o.thinking_request; delete o.caps; }
      o.name = str(e.name).trim() || str(e.base_url).trim();
      o.base_url = str(e.base_url).trim();
      o.model = model;
      o.api_key = str(e.api_key);
      o.internal = e.internal !== false;
      // 版本 34：上下文大小、一次最多写、看图，卡片上能填。空着（自动）就不带这一项。
      // 换了模型而这几项没动过：那是给原来那个模型填的，不带过去（上面已经删了）
      function size(key, min, max) {
        if (e[key] === undefined) return;
        var was = orig[key] ? String(orig[key]) : '';
        if (changed && str(e[key]).trim() === was) return;
        var r = sizeField(e[key], key, min, max);
        if (r.error || r.value == null) delete o[key]; else o[key] = r.value;
      }
      size('context_window', 4096, 10000000);
      size('max_output', 256, 1000000);
      size('max_images', 1, 2147483647);
      size('image_tokens', 1, 2147483647);
      if (e.thinking_request && !(changed && e.thinking_request === orig.thinking_request)) {
        if (e.thinking_request === 'auto') delete o.thinking_request; else o.thinking_request = e.thinking_request;
      }
      if (typeof e.context_from_name === 'boolean') o.context_from_name = e.context_from_name;
      if (e.vision !== undefined) {
        var wasV = orig.caps && orig.caps.vision === true ? 'yes' : orig.caps && orig.caps.vision === false ? 'no' : 'auto';
        if (!(changed && e.vision === wasV)) {
          var caps = {};
          Object.keys(o.caps && typeof o.caps === 'object' ? o.caps : {}).forEach(function (k) { caps[k] = o.caps[k]; });
          if (e.vision === 'yes') caps.vision = true; else if (e.vision === 'no') caps.vision = false; else delete caps.vision;
          if (Object.keys(caps).length) o.caps = caps; else delete o.caps;
        }
      }
      return o;
    });
  }

  /** /模型 卡片要的数据（版本 23）。d 是 GET /api/models 的回答：每个模型服务上实际有哪些模型。
   *  返回 { locked, services: [{ index, name, addr, alive, note, items: [{ id, current }] }], total }。
   *  正在用的 = 排在最前面那个服务上的那个模型；服务没列出它正在用的模型名时，把这个名字补在最前面。 */
  function modelChoices(d) {
    var list = d && Array.isArray(d.services) ? d.services : [];
    var total = 0;
    var services = list.filter(function (x) { return x && typeof x === 'object'; }).map(function (x, k) {
      var cur = str(x.model);
      var ids = strList(x.models).filter(function (v, n, arr) { return v && arr.indexOf(v) === n; });
      if (cur && ids.indexOf(cur) < 0) ids.unshift(cur);
      total += ids.length;
      return { index: typeof x.index === 'number' ? x.index : k, name: str(x.name) || str(x.base_url) || '模型服务 ' + (k + 1),
        addr: str(x.base_url), alive: x.alive === true ? true : x.alive === false ? false : null, note: str(x.note),
        expected: { name: str(x.name), base_url: str(x.base_url), model: cur },
        items: ids.map(function (id) { return { id: id, current: k === 0 && id === cur, set: id === cur }; }) };
    });
    return { locked: !!(d && d.locked), services: services, total: total };
  }

  /** 打开设置里"模型"那一节（/模型 卡片底下的按钮、没配模型时的提示都走这里）。 */
  function openModelSettings() {
    closeSlashCard();
    S.modelAdd = true;            // 到了那一页直接把"添加模型"那张表打开
    go('#/settings/model');
  }

  function flashEl(el) {
    if (!el || !el.classList) return;
    el.classList.add('is-flash');
    setTimeout(function () { el.classList.remove('is-flash'); }, 1600);
  }

  /** /模型：每个模型服务上有哪些模型，点一个就用它（下一句生效）；底下能去设置里添加、修改模型服务。
   *  后面写了名字就直接换（/模型 乙机）。老后端没有 /api/models 时退回只能调先后的那张卡片。 */
  function showModels(which, arg) {
    function refreshInfo() {
      return refreshSettings();
    }
    function done(r, fallback) {
      var cur = r && r.current ? r.current : {};
      toast('首选模型已设为「' + (cur.model || cur.name || fallback) + '」' + (cur.name && cur.model ? '（' + cur.name + '）' : '') + '。下一句开始生效。', 'info');
      return refreshInfo();
    }
    function pickName(name) { return api('POST', '/api/model', { name: name }).then(function (r) { return done(r, name); }); }
    function settingsBtn(text) {
      return h('button', { class: 'btn btn-sm', type: 'button', text: text, on: { click: function () { openModelSettings(); } } });
    }
    function choose(sv, id) {
      if (sv.alive !== true && !window.confirm((sv.note || '还无法确认该服务的可用性') +
          '。实际请求可能使用其他服务。仍将「' + id + '」设为首选吗？')) return Promise.resolve(false);
      return api('POST', '/api/model', { service: sv.index, model: id, expected: sv.expected }).then(function (r) { return done(r, id); });
    }
    var want = str(arg).trim();
    if (want) {
      // 服务上列出的其它模型也可以直接输入 ID。精确匹配优先，同名时要求用户在卡片中选择。
      return api('GET', '/api/models').then(function (data) {
        var mc = modelChoices(data), hits = [];
        if (mc.locked) throw new Error('模型由公司统一配置，无法在这里切换。');
        mc.services.forEach(function (sv) {
          var matches = sv.items.filter(function (it) { return it.id.toLowerCase() === want.toLowerCase(); });
          if (matches.length) matches.forEach(function (it) { hits.push({ svc: sv, id: it.id }); });
          else if (sv.name.toLowerCase() === want.toLowerCase() && sv.expected.model) hits.push({ svc: sv, id: sv.expected.model });
        });
        if (!hits.length) {
          // 保留按部分服务名/已配置 ID 查找，离线时仍需确认，防止绕过卡片的提示。
          var part = want.toLowerCase();
          mc.services.forEach(function (sv) {
            var id = sv.expected.model;
            if (id && (sv.name.toLowerCase().indexOf(part) >= 0 || id.toLowerCase().indexOf(part) >= 0)) hits.push({ svc: sv, id: id });
          });
        }
        if (hits.length > 1) throw new Error('有多个同名模型或服务。请用 /model 打开列表并选择对应的服务。');
        if (hits.length) return choose(hits[0].svc, hits[0].id);
        if (!mc.services.length) throw new Error('还没有配置模型服务。请打开 /model 添加模型。');
        throw new Error('没有找到这个模型或服务。请用 /model 查看列表。');
      }, function (e) { if (e.missing || e.status === 404) return pickName(want); throw e; });
    }

    function old(loading) {     // 老后端
      return api('GET', '/api/state').then(function (st) {
        if (!loading.isConnected) return;
        var rows = endpointRows(st || S.info);
        var wrap = h('div', {});
        if (!rows.length) wrap.appendChild(emptyRow('还没有配置模型。'));
        var ul = h('ul', { class: 'ver-list' });
        rows.forEach(function (m, i) {
          var b = i === 0 ? h('span', { class: 'tag', text: '正在用' }) : h('button', { class: 'btn btn-sm', type: 'button', text: '用这个' });
          if (i !== 0) b.addEventListener('click', guard(function () { return pickName(m.name || m.model).then(function () { if (wrap.isConnected) return showModels(which, ''); }); }));
          ul.appendChild(h('li', { class: 'ver-row' }, h('div', { class: 'ver-main' }, h('span', { text: m.name || m.model }),
            m.name && m.model ? h('span', { class: 'mono muted small', text: m.model }) : null), b));
        });
        wrap.appendChild(ul);
        wrap.appendChild(h('div', { class: 'model-foot' }, settingsBtn('添加别的模型')));
        openSlashCard(which, '模型', wrap);
      });
    }

    var wrap = h('div', { class: 'model-card' }, h('p', { class: 'muted small', text: '正在问各个模型服务有哪些模型…' }));
    openSlashCard(which, '模型', wrap);
    return api('GET', '/api/models').then(function (d) {
      var mc = modelChoices(d);
      clear(wrap);
      if (!mc.services.length) {
        wrap.appendChild(emptyRow('还没有配置模型服务，所以没有模型可选。'));
        wrap.appendChild(h('div', { class: 'model-foot' }, settingsBtn('添加模型')));
        return;
      }
      if (mc.locked) wrap.appendChild(h('p', { class: 'slash-card-note', text: '模型由公司统一配置，这里只能看，不能换。' }));
      else if (mc.total <= 1) wrap.appendChild(h('p', { class: 'slash-card-note', text: '当前只有一个候选模型。可在设置里添加模型服务。' }));
      else wrap.appendChild(h('p', { class: 'slash-card-note', text: '选择首选模型。实际请求会根据可用服务和看图等能力分配。' }));
      mc.services.forEach(function (sv) {
        wrap.appendChild(h('div', { class: 'model-svc' },
          h('span', { class: 'model-svc-name', text: sv.name }),
          sv.addr && sv.addr !== sv.name ? h('span', { class: 'mono muted small', text: sv.addr }) : null,
          h('span', { class: 'tag ' + (sv.alive !== true ? 'tag-warn' : ''), text: sv.alive === true ? '列表已响应' : sv.alive === false ? '连不上' : '列表不可用' })));
        if (sv.note) wrap.appendChild(h('p', { class: 'muted small model-svc-note', text: sv.note + '。' }));
        var ul = h('ul', { class: 'ver-list' });
        sv.items.forEach(function (it) {
          var b;
          if (it.current) b = h('span', { class: 'tag', text: '首选' });
          else if (mc.locked) b = null;
          else {
            b = h('button', { class: 'btn btn-sm', type: 'button', text: '用这个' });
            b.addEventListener('click', guard(function () {
              // 禁用有焦点的按钮会把键盘焦点丢到 body。切换期间只接受一次选择。
              if (wrap.contains(document.activeElement)) slashInput(which).focus();
              var buttons = Array.from(wrap.querySelectorAll('button:enabled'));
              buttons.forEach(function (button) { button.disabled = true; });
              return choose(sv, it.id).then(function (r) { if (r !== false && wrap.isConnected) return showModels(which, ''); })
                .finally(function () { buttons.forEach(function (button) { button.disabled = false; }); });
            }));
          }
          ul.appendChild(h('li', { class: 'ver-row' + (it.current ? ' is-current' : '') },
            h('div', { class: 'ver-main' }, h('span', { class: 'mono', text: it.id })), b));
        });
        if (sv.items.length) wrap.appendChild(ul);
      });
      if (!mc.locked) wrap.appendChild(h('div', { class: 'model-foot' }, settingsBtn('添加别的模型'),
        h('span', { class: 'muted small', text: '另一台机器、这台电脑上的 Ollama，或者云上的接口。' })));
    }, function (e) {
      if (!wrap.isConnected) return;
      if (e && (e.missing || e.status === 404)) return old(wrap);
      clear(wrap);
      wrap.appendChild(h('p', { class: 'form-error', role: 'alert', text: (e && e.message) || '没有问到。' }));
    });
  }

  /** /恢复：这个文件夹里哪些文件留有旧版本；点开一个，挑一份恢复。恢复前现在这份也会留一份，所以还能再撤回。 */
  function showVersions(which, arg) {
    var wid = S.wsId;
    if (!wid) { toast('先选一个文件夹。', 'info'); return; }
    var wrap = h('div', { class: 'ver-card' });
    function fail(e) { clear(wrap); wrap.appendChild(h('p', { class: 'form-error', role: 'alert', text: (e && e.message) || '没有成功。' })); }

    function files() {
      clear(wrap);
      wrap.appendChild(h('p', { class: 'muted small', text: '正在看…' }));
      return api('GET', apiUrl('/api/versions', { workspace: wid })).then(function (d) {
        clear(wrap);
        var list = versionFiles(d);
        if (!list.length) { wrap.appendChild(emptyRow('这个文件夹里还没有留下旧版本。文件被覆盖或删除之前，旧的那份会自动留着。')); return; }
        wrap.appendChild(h('p', { class: 'slash-card-note', text: '这些文件被改过或删过，旧的那份还留着：' }));
        var ul = h('ul', { class: 'ver-list' });
        list.forEach(function (f) {
          var b = h('button', { class: 'btn btn-sm', type: 'button', text: '看旧版本', 'aria-label': '看 ' + f.path + ' 的旧版本' });
          b.addEventListener('click', guard(function () { return one(f.path); }));
          ul.appendChild(h('li', { class: 'ver-row' },
            h('div', { class: 'ver-main' }, h('span', { class: 'mono', text: f.path }), f.exists ? null : h('span', { class: 'tag tag-warn', text: '已删除' })),
            h('span', { class: 'muted small', text: f.count + ' 份 · 最近 ' + listTime(f.last * 1000) }), b));
        });
        wrap.appendChild(ul);
      }, fail);
    }

    function one(path) {
      clear(wrap);
      wrap.appendChild(h('p', { class: 'muted small', text: '正在看…' }));
      return api('GET', apiUrl('/api/versions', { workspace: wid, path: path })).then(function (d) {
        clear(wrap);
        var vs = versionRows(d);
        var back = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '← 全部文件' });
        back.addEventListener('click', guard(files));
        wrap.appendChild(h('div', { class: 'ver-head' }, back, h('span', { class: 'mono', text: str(d && d.path) || path })));
        if (!vs.length) { wrap.appendChild(emptyRow('这个文件没有留下旧版本（只有被覆盖或删除过的文件才有）。')); return; }
        var ul = h('ul', { class: 'ver-list' });
        vs.forEach(function (v) {
          var b = h('button', { class: 'btn btn-sm', type: 'button', text: '恢复成这一份' });
          b.addEventListener('click', guard(confirmThen('把「' + path + '」恢复成 ' + v.when + ' 的那一份？现在这份会先留一份，还能再恢复回来。', function () {
            b.disabled = true;
            return api('POST', apiUrl('/api/versions/restore', { workspace: wid }), { path: path, id: v.id }).then(function () {
              toast('恢复了。恢复之前的那份也留着。', 'info');
              return one(path);
            }, function (e) { b.disabled = false; fail(e); });
          })));
          ul.appendChild(h('li', { class: 'ver-row' },
            h('div', { class: 'ver-main' }, h('span', { text: v.when }), h('span', { class: 'muted small', text: v.what + ' · ' + formatSize(v.size) })), b));
        });
        wrap.appendChild(ul);
      }, fail);
    }
    openSlashCard(which, '恢复文件', wrap);
    return str(arg).trim() ? one(str(arg).trim()) : files();
  }

  /** /状态 里"工具"那一行：点开看带了哪几组、没带哪几组。 */
  function toolsetDetails(r) {
    var ts = r.toolset;
    var det = h('details', { class: 'ts-det' }, h('summary', { text: r.value }));
    function grp(title, ids, on) {
      if (!ids.length) return null;
      return h('div', { class: 'ts-grp' }, h('div', { class: 'ts-cap', text: title }),
        h('div', { class: 'ts-chips' }, ids.map(function (id) {
          var list = ts.groups.length ? ts.groups : TOOLSET_CACHE.list;
          var g = (list || []).filter(function (x) { return x && str(x.id) === id; })[0];
          var tip = [g && g.desc && g.desc !== '常驻' ? str(g.desc) : '', g && Array.isArray(g.tools) ? g.tools.join('、') : ''].filter(Boolean).join('：');
          return h('span', { class: 'tag' + (on ? '' : ' is-off'), title: tip || null, text: toolsetName(id, list) });
        })));
    }
    function fill() {
      while (det.children.length > 1) det.removeChild(det.lastChild);
      append(det, [grp('带着的', ts.loaded, true), grp(ts.lazy ? '没带的（要用时它会自己加载）' : '', ts.unloaded, false),
        ts.chars_all ? h('p', { class: 'stat-hint', text: '全带上是' + approxChars(ts.chars_all) + '。按需加载给上下文小的模型省地方。' }) : null]);
    }
    fill();
    // 组的中文名和每组有哪些工具：GET /api/toolsets（只取一次；没有这个接口就用内置的名字）
    if (!ts.groups.length && !TOOLSET_CACHE.list && !TOOLSET_CACHE.loading) {
      TOOLSET_CACHE.loading = true;
      api('GET', '/api/toolsets').then(function (d) { TOOLSET_CACHE.list = Array.isArray(d) ? d : asList(d, 'toolsets'); fill(); },
        function () { TOOLSET_CACHE.list = []; });
    }
    return det;
  }

  /** 各功能一行：能用的打勾（由别的模型承担时写一句），不能用的写后端的原话，下面小字是"可以改用什么"。 */
  function featureList(lines, cls) {
    var ul = h('ul', { class: cls || 'feat-list' });
    lines.forEach(function (f) {
      var mark = f.ok ? h('span', { class: 'feat-mark is-ok', 'aria-hidden': 'true' }, icon('check', 12))
        : h('span', { class: 'feat-mark is-off', 'aria-hidden': 'true' }, icon('x', 12));
      var note = f.ok ? [f.unknown ? '模型能力还没确认，先按能用处理' : '', f.via].filter(Boolean).join('；') : '';
      ul.appendChild(h('li', { class: 'feat ' + (f.ok ? 'is-ok' : 'is-off') }, mark,
        h('div', { class: 'feat-text' },
          h('span', { class: 'feat-name' }, f.name, h('span', { class: 'sr-only', text: f.ok ? '：可以用' : '：不能用' })),
          note ? h('span', { class: 'feat-note', text: note }) : null,
          !f.ok ? h('span', { class: 'feat-reason', text: f.text }) : null,
          !f.ok && f.fallback ? h('span', { class: 'feat-fallback', text: f.fallback }) : null)));
    });
    return ul;
  }

  function showHelp(which) {
    var list = h('div', { class: 'slash-help', role: 'list' });
    var ctx = slashCtx(which);
    SLASH_COMMANDS.forEach(function (c) {
      // 别的模式（或老后端 / 新后端）才有的指令不列
      if (Array.isArray(c.space) && c.space.indexOf(str(ctx.mode)) < 0) return;
      var ok = slashAvailable(c, ctx);
      list.appendChild(h('button', { class: 'slash-help-row' + (ok ? '' : ' is-off'), type: 'button', role: 'listitem',
        title: ok ? '放进输入框' : availText(c, ctx),
        on: { click: function () {
          closeSlashCard(false);
          SL.off[which] = false;
          setInput(which, '/' + c.name + (c.arg ? ' ' : ''));
          slashUpdate(which);
        } } },
        h('span', { class: 'slash-cmd', text: '/' + c.name }),
        h('span', { class: 'slash-alias', text: '/' + c.alias }),
        h('span', { class: 'slash-desc', text: c.desc + (c.arg ? '  ' + c.arg : '') })));
    });
    var ns = (SL.skills || []).length, nt = 0;
    (S.templates || []).forEach(function (g) { nt += (g.items || []).length; });
    var foot = h('p', { class: 'slash-card-note', text: '@ 搜索工作区文件。用 + 上传附件或新建文件夹。输入 / 还可查找 ' + ns + ' 个技能和 ' + nt + ' 个提示词模板。模板不会自动发送。按 Ctrl + /（Mac 上 ⌘ + /）看快捷键。' });
    openSlashCard(which, '全部指令', h('div', {}, list, foot));
  }

  /* ---------------- 语音输入 ----------------
   * 点一下开始录音，再点一下结束并识别；Esc 取消。识别出的文字插入到输入框光标处，不自动发送。
   * 录音：getUserMedia + Web Audio 采集浮点样本（优先 AudioWorklet，不可用或收不到数据时换 ScriptProcessor），
   * 结束后在前端重采样到 16 kHz 单声道 16 位，编码成 WAV 发给 /api/transcribe。
   */

  var V = {
    state: 'idle',        // idle · starting 正在打开麦克风 · recording · transcribing
    which: null,          // 'home' 或 'composer'
    seq: 0,               // 每次开始、取消都加一；过期的回调据此丢弃
    ctx: null, stream: null, src: null, node: null, sink: null, kind: '',
    chunks: [], frames: 0, rate: 0, peak: 0, rms: 0,
    t0: 0, timer: null, watchdog: null, abort: null, startSid: null
  };

  var WORKLET_SRC = [
    'class CaCapture extends AudioWorkletProcessor {',
    '  constructor() { super(); this.buf = new Float32Array(2048); this.n = 0; }',
    '  process(inputs) {',
    '    var inp = inputs[0];',
    '    if (inp && inp.length && inp[0]) {',
    '      var len = inp[0].length, chs = inp.length;',
    '      for (var i = 0; i < len; i++) {',
    '        var v = 0;',
    '        for (var c = 0; c < chs; c++) v += inp[c][i];',
    '        this.buf[this.n++] = v / chs;',
    '        if (this.n === this.buf.length) { this.port.postMessage(this.buf); this.buf = new Float32Array(2048); this.n = 0; }',
    '      }',
    '    }',
    '    return true;',
    '  }',
    '}',
    "registerProcessor('ca-capture', CaCapture);"
  ].join('\n');

  function maxVoiceSeconds() {
    var m = Number(S.info && S.info.asr_max_seconds);
    return m > 0 ? m : 180;
  }

  function voiceTarget() {
    return S.route === 'home' ? 'home' : S.route === 'task' ? 'composer' : null;
  }

  function voiceButtons() {
    return { home: { btn: $('home-mic'), st: $('home-voice') }, composer: { btn: $('composer-mic'), st: $('composer-voice') } };
  }

  /** 按当前状态更新两个麦克风按钮和旁边的状态。 */
  function renderVoice() {
    var all = voiceButtons(), mac = isMac();
    var tip = '语音输入（' + (mac ? '⌘' : 'Ctrl') + ' + Shift + M）';
    ['home', 'composer'].forEach(function (w) {
      var b = all[w].btn, st = all[w].st;
      if (!b) return;
      var mine = V.which === w ? V.state : 'idle';
      b.classList.toggle('is-recording', mine === 'recording' || mine === 'starting');
      b.classList.toggle('is-busy', mine === 'transcribing');
      b.disabled = mine === 'transcribing' || (V.state !== 'idle' && V.which !== w);
      b.setAttribute('aria-pressed', mine === 'recording' || mine === 'starting' ? 'true' : 'false');
      var label = mine === 'recording' ? '停止录音并识别（Esc 取消）' : mine === 'starting' ? '正在打开麦克风，点一下取消'
        : mine === 'transcribing' ? '正在识别' : tip;
      b.setAttribute('aria-label', mine === 'idle' ? '语音输入' : label);
      b.title = label;
      if (!st) return;
      st.hidden = mine === 'idle';
      st.classList.toggle('is-recording', mine === 'recording');
      var time = st.querySelector('.voice-time'), meter = st.querySelector('.voice-meter'), msg = st.querySelector('.voice-msg');
      if (mine === 'recording') {
        setText(time, formatDuration((Date.now() - V.t0) / 1000));
        show(time, true); show(meter, true); setText(msg, '');
        var fill = meter && meter.firstChild;
        if (fill && fill.style) fill.style.transform = 'scaleX(' + meterLevel(V.rms).toFixed(3) + ')';
      } else {
        show(time, false); show(meter, false);
        setText(msg, mine === 'starting' ? '正在打开麦克风…' : mine === 'transcribing' ? '正在识别…' : '');
      }
    });
  }

  function isMac() { return /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || ''); }

  function toggleVoice(which) {
    which = which || voiceTarget();
    if (V.state === 'recording') return stopVoice();
    if (V.state === 'starting') { cancelVoice(true); return; }
    if (V.state === 'transcribing') { toast('正在识别，请稍等。', 'info'); return; }
    if (!which) { toast('在对话页才能语音输入。', 'info'); return; }
    return startVoice(which);
  }

  function voiceFail(kind, detail) {
    var e = voiceError(kind, detail);
    toast(e.text, 'error', e.settings ? { label: '去设置', run: function () { go('#/settings/model'); } } : null);
  }

  function startVoice(which) {
    if (V.state !== 'idle') return;
    if (S.info && S.info.asr_engine === 'off') { voiceFail('not-configured', '语音输入还没有开启。请到「设置 → 语音识别」里选择识别方式。'); return; }
    var AC = window.AudioContext || window.webkitAudioContext;
    var md = navigator.mediaDevices;
    if (!AC || !md || typeof md.getUserMedia !== 'function') { voiceFail('unsupported'); return; }
    var ctx;
    // 在点击的同一个调用里建 AudioContext 并 resume：Safari 只在用户操作里允许它开始运行
    try { ctx = new AC(); } catch (e) { voiceFail('unsupported'); return; }
    try { if (ctx.resume) ctx.resume().then(null, function () {}); } catch (e) { /* 忽略 */ }
    var my = ++V.seq;
    V.state = 'starting'; V.which = which; V.ctx = ctx; V.chunks = []; V.frames = 0; V.peak = 0; V.rms = 0;
    V.rate = ctx.sampleRate; V.startSid = S.sid; V.draftKey = S.draftKey[which];
    renderVoice();
    var p;
    try { p = md.getUserMedia({ audio: true }); } catch (e) { p = Promise.reject(e); }
    return Promise.resolve(p).then(function (stream) {
      if (my !== V.seq) { stopTracks(stream); return; }
      V.stream = stream;
      var tracks = stream.getAudioTracks ? stream.getAudioTracks() : [];
      tracks.forEach(function (t) {
        t.onended = function () { if (my === V.seq && V.state === 'recording') { toast('麦克风断开了，已用录到的部分识别。', 'info'); stopVoice(); } };
      });
      return attachCapture(ctx, stream, my).then(function () {
        if (my !== V.seq) return;
        V.state = 'recording';
        V.t0 = Date.now();
        V.timer = setInterval(guard(voiceTick), 100);
        renderVoice();
      });
    }).then(null, function (e) {
      if (my !== V.seq) return;
      resetVoice();
      voiceFail(e && e.name ? micErrorKind(e.name) : 'mic-failed');
    });
  }

  function onChunk(my, data) {
    if (my !== V.seq || (V.state !== 'recording' && V.state !== 'starting') || !data || !data.length) return;
    V.chunks.push(data);
    V.frames += data.length;
    var sum = 0, pk = V.peak;
    for (var i = 0; i < data.length; i++) { var x = data[i]; sum += x * x; if (x > pk) pk = x; else if (-x > pk) pk = -x; }
    V.peak = pk;
    V.rms = Math.sqrt(sum / data.length);
  }

  /** 接上采集节点。先试 AudioWorklet，失败就用 ScriptProcessor。 */
  function attachCapture(ctx, stream, my) {
    var src = ctx.createMediaStreamSource(stream);
    var sink = ctx.createGain();
    sink.gain.value = 0;                       // 节点要连到输出才会被驱动；音量设成 0，不会从扬声器放出来
    sink.connect(ctx.destination);
    V.src = src; V.sink = sink;
    return useWorklet(ctx, src, sink, my).then(function () {
      // 保险：一秒半后还没收到任何数据，换成 ScriptProcessor
      V.watchdog = setTimeout(function () {
        V.watchdog = null;
        if (my !== V.seq || V.state !== 'recording' || V.frames > 0) return;
        try { if (ctx.state === 'suspended' && ctx.resume) ctx.resume().then(null, function () {}); } catch (e) { /* 忽略 */ }
        disconnectNode();
        try { useScriptProcessor(ctx, src, sink, my); } catch (e) { cancelVoice(true); voiceFail('mic-failed'); }
      }, 1500);
    }, function () {
      useScriptProcessor(ctx, src, sink, my);
    });
  }

  function useWorklet(ctx, src, sink, my) {
    if (!ctx.audioWorklet || typeof window.AudioWorkletNode !== 'function' || !window.Blob || !window.URL) return Promise.reject(new Error('no worklet'));
    var url;
    try { url = URL.createObjectURL(new Blob([WORKLET_SRC], { type: 'application/javascript' })); } catch (e) { return Promise.reject(e); }
    return ctx.audioWorklet.addModule(url).then(function () {
      try { URL.revokeObjectURL(url); } catch (e) { /* 忽略 */ }
      if (my !== V.seq) return;
      var node = new window.AudioWorkletNode(ctx, 'ca-capture', { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
      node.port.onmessage = function (ev) { onChunk(my, ev.data); };
      src.connect(node);
      node.connect(sink);
      V.node = node; V.kind = 'worklet';
    }, function (e) {
      try { URL.revokeObjectURL(url); } catch (x) { /* 忽略 */ }
      throw e;
    });
  }

  function useScriptProcessor(ctx, src, sink, my) {
    if (my !== V.seq) return;
    var fn = ctx.createScriptProcessor || ctx.createJavaScriptNode;
    if (!fn) throw new Error('这个浏览器不能录音。');
    var node = fn.call(ctx, 4096, 1, 1);
    node.onaudioprocess = function (ev) { onChunk(my, new Float32Array(ev.inputBuffer.getChannelData(0))); };
    src.connect(node);
    node.connect(sink);
    V.node = node; V.kind = 'script';
  }

  function disconnectNode() {
    var n = V.node;
    V.node = null;
    if (!n) return;
    try { if (n.port) n.port.onmessage = null; } catch (e) { /* 忽略 */ }
    try { n.onaudioprocess = null; } catch (e) { /* 忽略 */ }
    try { n.disconnect(); } catch (e) { /* 忽略 */ }
    try { if (V.src) V.src.disconnect(n); } catch (e) { /* 忽略 */ }
  }

  function stopTracks(stream) {
    try { (stream.getTracks ? stream.getTracks() : []).forEach(function (t) { t.onended = null; t.stop(); }); } catch (e) { /* 忽略 */ }
  }

  /** 关掉麦克风和音频图。不改 state。 */
  function releaseAudio() {
    if (V.timer) { clearInterval(V.timer); V.timer = null; }
    if (V.watchdog) { clearTimeout(V.watchdog); V.watchdog = null; }
    disconnectNode();
    try { if (V.src) V.src.disconnect(); } catch (e) { /* 忽略 */ }
    try { if (V.sink) V.sink.disconnect(); } catch (e) { /* 忽略 */ }
    if (V.stream) stopTracks(V.stream);
    if (V.ctx && V.ctx.close) { try { V.ctx.close().then(null, function () {}); } catch (e) { /* 忽略 */ } }
    V.src = V.sink = V.stream = V.ctx = null;
  }

  function resetVoice() {
    releaseAudio();
    if (V.abort) { try { V.abort.abort(); } catch (e) { /* 忽略 */ } }
    V.abort = null;
    V.state = 'idle';
    V.chunks = [];
    V.frames = 0;
    renderVoice();
  }

  /** 取消本次录音或识别，什么都不放进输入框。 */
  function cancelVoice(quiet) {
    if (V.state === 'idle') return false;
    V.seq++;
    resetVoice();
    if (!quiet) toast('已取消语音输入。', 'info');
    return true;
  }

  function voiceTick() {
    if (V.state !== 'recording') return;
    var el = (Date.now() - V.t0) / 1000;
    if (el >= maxVoiceSeconds()) {
      toast('一次最多录 ' + formatDuration(maxVoiceSeconds()) + '，已自动结束并开始识别。', 'info');
      stopVoice();
      return;
    }
    renderVoice();
  }

  /** 结束录音并识别。 */
  function stopVoice() {
    if (V.state === 'starting') { cancelVoice(true); return; }
    if (V.state !== 'recording') return;
    var which = V.which, rate = V.rate, peak = V.peak;
    var pcm = concatSamples(V.chunks, Math.floor(maxVoiceSeconds() * rate));
    releaseAudio();
    V.chunks = [];
    if (!pcm.length) { resetVoice(); voiceFail('silent'); return; }
    if (pcm.length / rate < 0.4) { resetVoice(); toast('说话时间太短，没有识别。', 'info'); return; }
    if (peak < SILENCE_PEAK) { resetVoice(); voiceFail('silent'); return; }
    var wav = encodeWav(resample(pcm, rate, VOICE_RATE), VOICE_RATE);
    pcm = null;
    var my = V.seq;
    V.state = 'transcribing';
    renderVoice();
    var ctl = typeof window.AbortController === 'function' ? new window.AbortController() : null;
    V.abort = ctl;
    var timedOut = false;
    var timer = setTimeout(function () { timedOut = true; if (ctl) ctl.abort(); }, 150000);
    var opt = { method: 'POST', headers: { 'X-Token': S.token, 'Content-Type': 'audio/wav' }, body: new Blob([wav], { type: 'audio/wav' }), cache: 'no-store' };
    if (ctl) opt.signal = ctl.signal;
    return fetch('/api/transcribe', opt).then(function (r) {
      return r.text().then(function (txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
        if (!r.ok) { var err = new Error('transcribe'); err.status = r.status; err.detail = data && data.error; throw err; }
        return data;
      });
    }).then(function (d) {
      clearTimeout(timer);
      if (my !== V.seq) return;
      V.abort = null;
      resetVoice();
      var text = str(d && d.text).trim();
      if (!text) { voiceFail('empty'); return; }
      putVoiceText(which, text);
    }, function (e) {
      clearTimeout(timer);
      if (my !== V.seq) return;
      V.abort = null;
      resetVoice();
      if (timedOut) voiceFail('timeout');
      else voiceFail(e && e.status ? httpErrorKind(e.status) : 'offline', e && e.detail);
    });
  }

  /** 把识别结果放进输入框的光标处。用户已经离开原来的页面时不放，改为提示并可复制。 */
  function putVoiceText(which, text) {
    var c = composerFor(which), input = c.input;
    var moved = V.draftKey !== S.draftKey[which] || (which === 'home' ? S.route !== 'home' : (S.route !== 'task' || S.sid !== V.startSid));
    if (!input || moved) {
      toast('识别好了，但你已经离开了原来的页面，文字没有放进输入框：' + clip(text, 60), 'info',
        navigator.clipboard && navigator.clipboard.writeText ? { label: '复制文字', run: function () {
          return navigator.clipboard.writeText(text).then(function () { toast('已复制。', 'info'); });
        } } : null);
      return;
    }
    var r = insertAtCursor(input.value, input.selectionStart, input.selectionEnd, text);
    input.value = r.value;     // 只写纯文本到 value
    try { input.focus(); input.setSelectionRange(r.caret, r.caret); } catch (e) { /* 忽略 */ }
    if (which !== 'home') autosize(input);
    updateSendBtn(which);
  }

  /* ---------------- 批准方式 ---------------- */

  function modeOf(id) {
    for (var i = 0; i < MODES.length; i++) if (MODES[i].id === id) return MODES[i];
    return MODES[1];
  }

  function renderModelButtons() {
    var ep = endpointRows(S.info)[0] || {};
    var label = str(ep.model || ep.name || (S.info.mock ? '演示模型' : '添加模型'));
    ['home-model', 'composer-model'].forEach(function (id) {
      var b = $(id);
      if (!b) return;
      b.title = '首选模型 · ' + label + '（切换或查看可用服务）';
      b.setAttribute('aria-label', '选择模型，当前首选 ' + label);
      clear(b);
      append(b, [h('span', { text: label.split('/').pop() || label }), icon('expand', 13)]);
    });
  }

  function renderModeButtons() {
    renderModelButtons();
    var m = modeOf(S.info.approval_mode);
    ['home-mode', 'composer-mode'].forEach(function (id) {
      var b = $(id);
      if (!b) return;
      clear(b);
      append(b, [icon('shield', 16), h('span', { class: 'mode-name', text: m.label }), icon('expand', 12)]);
      b.setAttribute('aria-label', '批准方式 ' + m.label + (S.info.approval_locked ? '，公司统一设置' : ''));
      b.title = m.desc + (S.info.approval_locked ? '（公司统一设置）' : '（所有窗口共用）');
      b.disabled = !!S.savingMode;
    });
  }

  function openModeMenu(btn) {
    openPop('mode-menu', btn, function (menu) {
      menu.appendChild(h('div', { class: 'menu-caption', text: S.info.approval_locked ? '由公司统一设置，无法在此更改' : '批准方式 · 所有窗口共用' }));
      MODES.forEach(function (m) {
        var cur = m.id === (S.info.approval_mode || 'auto');
        menu.appendChild(h('button', { class: 'menu-item' + (cur ? ' is-current' : ''), type: 'button', role: 'menuitemradio',
          'aria-checked': cur ? 'true' : 'false', disabled: !!S.info.approval_locked, on: { click: function () { var from = pop.btn; closeMenus(true); var out = setMode(m.id); backToComposer(from); return out; } } },
          h('span', { class: 'mi-label', text: m.label }), h('span', { class: 'mi-desc', text: m.desc })));
      });
      menu.appendChild(h('div', { class: 'menu-foot', text: '工具、网站和公司规则仍生效。待批准的操作需单独处理。' }));
    });
    var cur = $('mode-menu') && !$('mode-menu').hidden ? $('mode-menu').querySelector('.is-current') : null;
    if (cur) cur.focus();
  }

  var settingsRequest = 0;

  function syncApprovalPanel() {
    var current = S.info.approval_mode;
    if (!current) return;
    var label = document.querySelector('.set-row[data-id="approval"] .set-row-val');
    if (label) label.textContent = modeOf(current).label;
    var panel = document.querySelector('#approval-section');
    if (panel) {
      if (S.info.approval_locked && !panel.classList.contains('is-locked')) lockSection(panel, ['approval_mode'], ['approval_mode']);
      if (!S.info.approval_locked && panel.classList.contains('is-locked')) {
        panel.classList.remove('is-locked');
        var note = panel.querySelector('.locked-note');
        if (note) note.remove();
      }
      panel.querySelectorAll('input[name="approval_mode"]').forEach(function (r) {
        r.checked = r.value === current;
        r.disabled = !!(S.info.approval_locked || S.savingMode);
        r.setAttribute('aria-disabled', String(r.disabled));
      });
    }
    if (S.info.tool_settings) document.querySelectorAll('[data-tool-setting]').forEach(function (s) {
      s.value = S.info.tool_settings[s.getAttribute('data-tool-setting')] || 'default';
    });
  }

  /** 公司下发、本机另一个窗口、断线重连都以服务的生效值为准，不动其他设置草稿。 */
  function refreshSettings() {
    var req = ++settingsRequest;
    return api('GET', '/api/state').then(function (st) {
      if (req !== settingsRequest || !st || !st.approval_mode) return;
      var before = S.info;
      var modeChanged = st.approval_mode !== before.approval_mode || st.approval_locked !== before.approval_locked;
      var modelChanged = JSON.stringify(st.endpoints) !== JSON.stringify(before.endpoints) || st.endpoints_locked !== before.endpoints_locked;
      S.info = st;
      if (modeChanged || modelChanged) renderModeButtons();
      syncApprovalPanel();
      if (modeChanged) {
        if ($('mode-menu') && !$('mode-menu').hidden) closeMenus();
        if (SL.which) slashUpdate(SL.which);
        if (!S.savingMode) toast('当前批准方式已更新为「' + modeOf(st.approval_mode).label + '」。', 'info');
      }
      if (modelChanged) {
        // 只有仍在看的模型列表需要刷新；切换完成时不重新打开已关闭的卡片。
        if (SL.card && $('slash-card').querySelector('.model-card')) {
          if ($('slash-card').contains(document.activeElement)) slashInput(SL.card).focus();
          showModels(SL.card, '').then(null, report);
        }
        loadCaps();
      }
    }, function () { /* 暂时离线，重连时再读取。过时的提交由服务端拒绝。 */ });
  }

  function setMode(id) {
    if (S.info.approval_locked || S.savingMode || S.info.approval_mode === id) {
      syncApprovalPanel();
      if (S.info.approval_locked) toast('批准方式由公司统一设置。', 'info');
      return;
    }
    S.savingMode = true;
    renderModeButtons();
    syncApprovalPanel();
    return api('POST', '/api/settings', { approval_mode: id }).then(function () {
      return refreshSettings().then(function () {
        if (S.info.approval_mode === id) toast('批准方式改成了「' + modeOf(id).label + '」。所有窗口共用。', 'info');
      });
    }, function (err) {
      return refreshSettings().then(function () { throw err; });
    }).finally(function () {
      S.savingMode = false;
      renderModeButtons();
      syncApprovalPanel();
    });
  }

  /* ---------------- 两种工作模式：总开关、导航、新对话页 ---------------- */

  function modeName(id) { var m = findModeById(S.modes, id); return m ? m.name : str(id); }

  /** 切到另一个模式（不跳页面；跳页面由 route 管）：对话列表、搜索、建议、导航都换成那个模式的。 */
  function applyMode(id) {
    if (!findModeById(S.modes, id) || id === S.mode) return;
    S.mode = id;
    try { localStorage.setItem('ca.mode', id); } catch (e) { /* 忽略 */ }
    resetSearch(true);
    S.listLoading = true;
    S.templates = S.tplBy[id] || [];
    S.tplMore = false;
    switchDraft('home', homeDraftKey());
    renderModeSwitch();
    renderNav();
    renderTaskList();
    loadSessions().then(null, report);
    loadTemplates();
    if (id === 'hspace' && !S.libs) loadLibraries();
  }

  /** 用户点了总开关：去那个模式的新对话页。 */
  function switchMode(id) {
    // 先换模式再跳：go() 会给没写模式的地址补上"当前模式"，而 CariAi 的地址不带前缀，
    // 不先换的话，从 Hspace 点 CariAi 会被补回 #/hspace，等于没切
    applyMode(id);
    go(buildHash(id, 'new'));
  }

  /** 滑动的选中框（版本 25，照用户 NW 项目的做法）：容器里只放一个绝对定位的框，选中项变了就量出它的位置和大小，
   *  框自己滑过去（transform + width/height 的过渡在 app.css 里）；选中项自己的底色让出来（容器上的 slide-on）。
   *  box：容器；pick()：现在选中的那个元素，没有返回 null；variant：框的样子（slide-ring = 只有一圈边）。
   *  容器被清空重画过就把框放回去；容器大小变了自己重量。第一次出现直接到位，不从角落飞过来。 */
  function slideBox(box, pick, variant) {
    if (!box || !box.classList) return;
    var st = box._slide;
    if (!st) {
      st = box._slide = { ind: h('span', { class: 'slide-ind' + (variant ? ' ' + variant : ''), 'aria-hidden': 'true' }), shown: false, pick: null };
      box.classList.add('has-slide');
      var again = function () { slideBox(box); };
      if (typeof ResizeObserver !== 'undefined') { try { new ResizeObserver(again).observe(box); } catch (e) { /* 老浏览器 */ } }
      window.addEventListener('resize', again);
    }
    if (pick) st.pick = pick;
    var ind = st.ind;
    if (ind.parentNode !== box) box.appendChild(ind);
    var el = null;
    try { el = st.pick ? st.pick() : null; } catch (e) { el = null; }
    if (!el || !box.contains(el) || !el.offsetWidth || !el.offsetHeight) {
      ind.hidden = true; st.shown = false; box.classList.remove('slide-on');
      return;
    }
    var br = box.getBoundingClientRect(), r = el.getBoundingClientRect();
    var x = r.left - br.left - box.clientLeft + box.scrollLeft, y = r.top - br.top - box.clientTop + box.scrollTop;
    var jump = !st.shown;
    if (jump) ind.style.transition = 'none';
    ind.style.borderRadius = getComputedStyle(el).borderRadius;
    ind.style.width = r.width + 'px';
    ind.style.height = r.height + 'px';
    ind.style.transform = 'translate3d(' + Math.round(x * 100) / 100 + 'px, ' + Math.round(y * 100) / 100 + 'px, 0)';
    ind.hidden = false; st.shown = true; box.classList.add('slide-on');
    if (jump) { void ind.offsetWidth; ind.style.transition = ''; }
  }

  /** 侧栏里三处选中框：左上角的模式切换、对话列表、底下的页面导航。选中项一变就调。 */
  function slideNav() {
    slideBox($('mode-switch'), function () { return document.querySelector('#mode-switch .ms-tab.is-on'); });
    slideBox($('task-list'), function () { return document.querySelector('#task-list .task-item.is-current'); });
    slideBox($('nav'), function () { return document.querySelector('#nav .nav-btn[aria-current]'); });
  }

  function renderModeSwitch() {
    var box = $('mode-switch');
    if (!box) return;
    document.body.classList.toggle('has-modes', S.modes.length > 0);
    if (S.mode) document.body.setAttribute('data-workmode', S.mode); else document.body.removeAttribute('data-workmode');
    show(box, S.modes.length > 0);
    if (!S.modes.length) return;
    var focused = box.contains(document.activeElement);
    clear(box);
    S.modes.forEach(function (m, i) {
      var sel = m.id === S.mode;
      box.appendChild(h('button', { class: 'ms-tab' + (sel ? ' is-on' : ''), type: 'button', role: 'tab', id: 'ms-' + m.id,
        'aria-selected': sel ? 'true' : 'false', tabindex: sel ? '0' : '-1', 'data-mode': m.id,
        title: m.tagline ? m.name + '：' + m.tagline : m.name,
        on: {
          click: function () { switchMode(m.id); },
          keydown: function (e) {
            var n = S.modes.length, j = -1;
            if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % n;
            else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i + n - 1) % n;
            else if (e.key === 'Home') j = 0;
            else if (e.key === 'End') j = n - 1;
            if (j < 0) return;
            e.preventDefault();
            switchMode(S.modes[j].id);
            var b = $('ms-' + S.modes[j].id);
            if (b) b.focus();
          }
        } },
        h('span', { class: 'ms-name', text: m.name }),
        h('span', { class: 'ms-short', 'aria-hidden': 'true', text: m.name.charAt(0) })));
    });
    if (focused) { var cur = $('ms-' + S.mode); if (cur) cur.focus(); }
    slideNav();
  }

  var PAGE_KB_OLD = PAGES.kb;
  var PAGE_KB_NEW = { title: '知识库', sub: '资料库收的是电脑上或共享盘里的文件夹。程序只读不改；删掉资料库只删索引，不动文件。' };

  /** 侧栏导航：两个模式一样，Hspace 里"知识库"排第一。老后端照旧（"资料"排第一）。 */
  function renderNav() {
    var nav = $('nav');
    if (!nav) return;
    PAGES.kb = S.modes.length ? PAGE_KB_NEW : PAGE_KB_OLD;
    var items = navItems(S.mode);
    var btns = nav.querySelectorAll('.nav-btn[data-view]');
    for (var i = 0; i < btns.length; i++) btns[i].hidden = items.indexOf(btns[i].getAttribute('data-view')) < 0;
    items.forEach(function (v) {
      var b = nav.querySelector('.nav-btn[data-view="' + v + '"]');
      if (b) nav.appendChild(b);
    });
    var kb = nav.querySelector('.nav-btn[data-view="kb"]');
    if (kb) { var t = kb.querySelector('.nav-text'); setText(t, PAGES.kb.title); kb.title = PAGES.kb.title; }
  }

  /* ---------------- 资料库（Hspace 的底子） ---------------- */

  var libsReq = null;
  function loadLibraries() {
    if (!S.modes.length) return Promise.resolve([]);
    if (libsReq) return libsReq;
    libsReq = api('GET', '/api/libraries').then(function (d) {
      S.libs = normalizeLibraries(d);
      S.libsMissing = false;
    }, function (e) {
      if (e && (e.missing || e.status === 404 || e.status === 405)) { S.libs = []; S.libsMissing = true; }
      else if (!S.libs) S.libs = [];
    }).then(function () {
      libsReq = null;
      S.libsAt = Date.now();
      var ids = S.libs.map(function (l) { return l.id; });
      S.scope = S.scope.filter(function (x) { return ids.indexOf(x) >= 0; });
      if (S.route === 'home') renderHomeKb();
      return S.libs;
    });
    return libsReq;
  }

  /** 收录进度事件：资料库列表、新对话页的状态行、知识库页都跟着变。 */
  function onKbProgress(p) {
    if (!p || typeof p !== 'object' || !p.library_id) return;
    S.lastKbEvent = Date.now();
    if (Array.isArray(S.libs)) S.libs = S.libs.map(function (l) { return applyKbProgress(l, p); });
    if (S.kbLive) { try { S.kbLive(p); } catch (e) { if (window.console) console.error(e); } }
    if (S.route === 'home' && S.mode === 'hspace') renderHomeKb();
  }

  /** 文档卡片的进度事件（第 1.5 节，不落账）：资料库上的"摘要 180 / 212"跟着变。 */
  function onKbCards(p) {
    if (!p || typeof p !== 'object' || !p.library_id) return;
    if (Array.isArray(S.libs)) S.libs = S.libs.map(function (l) { return applyKbCards(l, p); });
    if (S.kbLive) { try { S.kbLive(Object.assign({ __cards: true }, p)); } catch (e) { if (window.console) console.error(e); } }
  }

  /** Hspace 新对话页输入框下面：范围一行 + 状态一行；一份资料都没有时是一句话加一个按钮。 */
  function renderHomeKb() {
    var box = $('home-kb');
    if (!box) return;
    var on = S.mode === 'hspace' && !S.libsMissing;
    show(box, on);
    if (!on) return;
    clear(box);
    if (!S.libs) { loadLibraries(); return; }
    if (!S.libs.length) {
      box.classList.add('is-empty');
      box.appendChild(h('p', { class: 'hk-empty' },
        h('span', { text: '还没有资料。' }),
        h('button', { class: 'hk-add', type: 'button', disabled: S.picking, on: { click: function () { return newLibraryFlow(''); } } },
          icon(IC_FOLDER, 14), h('span', { text: S.picking ? '正在等你选择文件夹…' : '添加一个放 SOP 的文件夹' }))));
      return;
    }
    box.classList.remove('is-empty');
    var st = kbStatusText(S.libs, gate('semantic_search'));
    box.appendChild(h('div', { class: 'hk-row' },
      h('button', { class: 'scope-btn', type: 'button', 'aria-haspopup': 'menu', 'aria-expanded': 'false',
        title: '选这次查哪些资料库',
        on: { click: function (e) { openScopeMenu(e.currentTarget, 'home'); } } },
        icon('book', 14), h('span', { class: 'scope-label', text: '查：' }), h('span', { class: 'scope-val', text: scopeLabel(scopeLibs(), getScope('home'), S.docNames) }),
        icon('down', 12))));
    box.appendChild(h('p', { class: 'hk-status', title: st.reason || null },
      h('span', { text: st.head }), st.busy ? h('span', { class: 'hk-tail', text: st.busy }) : null,
      st.tail ? h('span', { class: 'hk-tail', text: st.tail }) : null));
  }

  /* ---------- 检索范围：资料库、标签、指定文件（第 2.4、7.2 节） ----------
   * home：新对话页（下一个对话的范围，存在 S.scope / S.scopeTags / S.scopeDocs）；
   * composer：当前对话（S.view.libraries / tags / docs，改了立刻 PATCH 到后端）。 */

  function scopeTarget(which) { return which === 'composer' && S.sid && S.view ? 'session' : 'home'; }

  function getScope(which) {
    if (scopeTarget(which) === 'session') return normScope({ libraries: S.view.libraries, docs: S.view.docs, tags: S.view.tags });
    return normScope({ libraries: S.scope, docs: S.scopeDocs, tags: S.scopeTags });
  }

  /** 改范围。对话里的改动发给后端，失败就退回去。 */
  function setScope(which, next, quiet) {
    next = normScope(next);
    if (scopeTarget(which) === 'session') {
      var v = S.view, sid = v.sid, old = getScope(which), body = {};
      ['libraries', 'docs', 'tags'].forEach(function (k) { if (old[k].join('\n') !== next[k].join('\n')) body[k] = next[k]; });
      if (!Object.keys(body).length) return Promise.resolve();
      v.libraries = next.libraries; v.docs = next.docs; v.tags = next.tags;
      S.scopeEdits = (S.scopeEdits || 0) + 1;
      renderScopeChips('composer');
      return api('PATCH', '/api/sessions/' + encodeURIComponent(sid), body).then(function () {
        if (!quiet) toast('这个对话接下来查：' + scopeLabel(S.libs || [], next, S.docNames) + '。', 'info');
      }, function (e) {
        if (S.view && S.view.sid === sid) { S.view.libraries = old.libraries; S.view.docs = old.docs; S.view.tags = old.tags; renderScopeChips('composer'); }
        throw e;
      });
    }
    S.scope = next.libraries; S.scopeDocs = next.docs; S.scopeTags = next.tags;
    renderHomeKb();
    renderScopeChips('home');
    return Promise.resolve();
  }

  /** 后端有没有标签、指定文件这一套（资料库列表里带 cards / tags 字段）。 */
  function scopeV2() { return (S.libs || []).some(function (l) { return l.v2; }); }

  /** 范围菜单里能选的资料库：停用了的不算。 */
  function scopeLibs() { return (S.libs || []).filter(function (l) { return l.enabled !== false; }); }

  /** 输入框上方的小标签：选了哪些资料库（没选全部时）、标签、文件；每个可以点 × 去掉。 */
  function renderScopeChips(which) {
    var box = $(which + '-scope');
    if (!box) return;
    clear(box);
    var on = S.mode === 'hspace' && !S.libsMissing && (which === 'home' || (S.view && (S.view.mode === 'hspace' || !S.view.mode) && S.sid));
    // 对话页里资料库列表可能还没取过：取到了再画一次
    if (on && !S.libs) { loadLibraries().then(function () { if (S.libs) renderScopeChips(which); }); }
    var chips = on ? scopeChips(scopeLibs(), getScope(which), S.docNames) : [];
    // 对话里存的只有文档编号：名字还不知道时取一次文档列表，取到了再画
    var unknown = on ? getScope(which).docs.filter(function (id) { return !S.docNames[id] && !DOCS_CACHE.tried[id]; }) : [];
    if (unknown.length && !S.docNamesLoading && scopeV2()) {
      unknown.forEach(function (id) { DOCS_CACHE.tried[id] = true; });
      S.docNamesLoading = true;
      loadAllDocs().then(function () { S.docNamesLoading = false; renderScopeChips(which); }, function () { S.docNamesLoading = false; });
    }
    box.hidden = !chips.length;
    if (!chips.length) return;
    box.appendChild(h('span', { class: 'sc-label', text: '只查' }));
    chips.forEach(function (c) {
      box.appendChild(h('span', { class: 'sc-chip sc-' + c.kind, title: c.kind === 'doc' ? '只在这份文件里找' : c.kind === 'tag' ? '只在带这个标签的文件里找' : '只查这个资料库' },
        c.kind === 'doc' ? icon(IC_FILE, 12) : c.kind === 'lib' ? icon('book', 12) : null,
        h('span', { class: 'sc-text', text: c.kind === 'doc' ? fileName(c.label) : c.label }),
        h('button', { class: 'sc-x', type: 'button', 'aria-label': '不再限定：' + c.label, title: '去掉', text: '×', on: { click: function () {
          var cur = getScope(which);
          if (c.kind === 'lib') cur.libraries = cur.libraries.filter(function (x) { return x !== c.id; });
          if (c.kind === 'tag') cur.tags = cur.tags.filter(function (x) { return x !== c.id; });
          if (c.kind === 'doc') cur.docs = cur.docs.filter(function (x) { return x !== c.id; });
          var inp = composerFor(which).input;
          return Promise.resolve(setScope(which, cur, true)).then(function () { if (inp) inp.focus(); });
        } } })));
    });
  }

  /** "查哪些资料库"的小菜单：带勾选，点了不关，至少留一个库。新后端多两样：按标签、指定文件…。
   *  target：home（新对话页）或 session（当前对话）。 */
  function openScopeMenu(btn, target) {
    var which = target === 'session' ? 'composer' : 'home';
    var libs = scopeLibs();
    if (!libs.length) { go('#/kb'); return; }
    function build(menu) {
      clear(menu);
      var sc = getScope(which), sel = sc.libraries.filter(function (id) { return libs.some(function (l) { return l.id === id; }); });
      var all = !sel.length || sel.length === libs.length;
      menu.appendChild(h('div', { class: 'menu-caption', text: target === 'session' ? '这个对话查哪些资料库' : '这次查哪些资料库' }));
      menu.appendChild(scopeItem('全部资料库', '', all, function () { sc.libraries = []; return setScope(which, sc); }, 'menuitemradio'));
      menu.appendChild(h('div', { class: 'menu-sep' }));
      libs.forEach(function (l) {
        var on = all || sel.indexOf(l.id) >= 0;
        menu.appendChild(scopeItem(l.name, groupNum(l.docs) + ' 份' + (l.shared ? ' · 公司' : '') + (l.state === 'indexing' ? ' · 正在收录' : ''), on, function () {
          sc.libraries = toggleScope(libs, sel, l.id);
          return setScope(which, sc);
        }, 'menuitemcheckbox'));
      });
      if (scopeV2()) {
        menu.appendChild(h('div', { class: 'menu-sep' }));
        menu.appendChild(menuItem('指定文件…', sc.docs.length ? '已选 ' + sc.docs.length + ' 份。也可以在输入框里打 #' : '只在某几份文件里找。也可以在输入框里打 #',
          function () { setTimeout(function () { openDocPicker(btn, which); }, 0); }));
        var inLibs = all ? libs : libs.filter(function (l) { return sel.indexOf(l.id) >= 0; });
        var tags = mergeTags(inLibs).slice(0, 16);
        sc.tags.forEach(function (t) { if (!tags.some(function (x) { return x.tag === t; })) tags.push({ tag: t, docs: 0 }); });
        if (tags.length) {
          menu.appendChild(h('div', { class: 'menu-sep' }));
          menu.appendChild(h('div', { class: 'menu-caption', text: '按标签：只查带这些标签的文件' }));
          // 标签排成一行行的小块（仍然是菜单项，上下键能走到）
          menu.appendChild(h('div', { class: 'scope-tags', role: 'group', 'aria-label': '按标签' }, tags.map(function (t) {
            var on = sc.tags.indexOf(t.tag) >= 0;
            return h('button', { class: 'menu-item scope-tag' + (on ? ' is-checked' : ''), type: 'button', role: 'menuitemcheckbox',
              'aria-checked': on ? 'true' : 'false', title: t.docs ? t.docs + ' 份文件带这个标签' : null,
              on: { click: function (e) { return keepFocus(e, function () { sc.tags = toggleIn(sc.tags, t.tag); return setScope(which, sc); }); } } },
              on ? icon('check', 11) : null, h('span', { text: t.tag }), t.docs ? h('span', { class: 'chip-n', text: String(t.docs) }) : null);
          })));
        }
      }
      menu.appendChild(h('div', { class: 'menu-sep' }));
      menu.appendChild(menuItem('管理知识库…', '', function () { go('#/kb'); }));
    }
    /** 点了一项：改完重画菜单，焦点留在同一项上。 */
    function keepFocus(e, run) {
      var menu = $('scope-menu'), items = Array.prototype.slice.call(menu.querySelectorAll('.menu-item'));
      var idx = items.indexOf(e.currentTarget);
      return Promise.resolve(run()).then(function () {
        if (menu.hidden) return;
        build(menu);
        var again = menu.querySelectorAll('.menu-item')[idx];
        if (again) again.focus();
      });
    }
    function scopeItem(label, desc, checked, run, role) {
      return h('button', { class: 'menu-item scope-item' + (checked ? ' is-checked' : ''), type: 'button', role: role,
        'aria-checked': checked ? 'true' : 'false',
        on: { click: function (e) { return keepFocus(e, run); } } },
        h('span', { class: 'scope-check', 'aria-hidden': 'true' }, checked ? icon('check', 12) : null),
        h('span', { class: 'mi-label', text: label }), desc ? h('span', { class: 'mi-desc', text: desc }) : null);
    }
    openPop('scope-menu', btn, build);
  }

  /** 所有启用的资料库里的文档（每个库一分钟内用缓存）。"#"和"指定文件…"用。 */
  function loadAllDocs() {
    var libs = scopeLibs();
    return Promise.all(libs.map(function (l) {
      var c = DOCS_CACHE.byLib[l.id];
      if (c && Date.now() - c.at < 60000) return Promise.resolve(c.docs.map(function (d) { return Object.assign({ library: l.name }, d); }));
      return api('GET', '/api/libraries/' + encodeURIComponent(l.id) + '/docs').then(function (d) {
        var docs = asList(d, 'docs').map(normDoc).filter(Boolean);
        DOCS_CACHE.byLib[l.id] = { at: Date.now(), docs: docs };
        docs.forEach(function (x) { if (x.id) S.docNames[x.id] = x.title || fileName(x.path); });
        return docs.map(function (x) { return Object.assign({ library: l.name }, x); });
      }, function () { return []; });
    })).then(function (lists) { return [].concat.apply([], lists); });
  }

  /** 按文件名、摘要、关键词、标签找文档。新后端用 GET /api/kb/docs?q=（它会看关键词）；没有这个接口或没写字时在本地筛。
   *  all 是 loadAllDocs() 的结果（本地筛、补库名用）。停用了的库里的文件不列。 */
  function findDocs(q, limit, all) {
    var k = str(q).trim();
    var local = function () { return searchDocs(all || [], k, limit); };
    if (!k || DOCS_CACHE.remoteMissing) return Promise.resolve(local());
    var on = {};
    scopeLibs().forEach(function (l) { on[l.id] = l.name; });
    return api('GET', apiUrl('/api/kb/docs', { q: k })).then(function (d) {
      return asList(d, 'docs').map(normDoc).filter(function (x) { return x && x.id && (!x.library_id || on[x.library_id] != null); })
        .map(function (x) { if (!x.library && x.library_id) x.library = on[x.library_id]; S.docNames[x.id] = x.title || fileName(x.path); return x; })
        .slice(0, limit || 30);
    }, function (e) {
      if (e && (e.missing || e.status === 404 || e.status === 405)) DOCS_CACHE.remoteMissing = true;
      return local();
    });
  }

  /** "指定文件…"：一个搜索框，按文件名和摘要找，可以选几份。勾了立刻生效，Esc 或"好了"关上。 */
  function openDocPicker(btn, which) {
    var anchor = btn && document.contains(btn) ? btn : composerFor(which).input;
    openPop('doc-pop', anchor, function (m) {
      var q = h('input', { type: 'search', class: 'dp-q', placeholder: '按文件名或摘要找', 'aria-label': '按文件名或摘要找文件' });
      var list = h('div', { class: 'dp-list', role: 'group', 'aria-label': '文件' }, h('p', { class: 'muted small dp-empty', text: '正在读取…' }));
      var docs = [], found = null, fseq = 0;
      function search() {
        var me = ++fseq;
        return findDocs(q.value, 40, docs).then(function (r) { if (me === fseq) { found = r; draw(); } });
      }
      function draw() {
        clear(list);
        var sc = getScope(which);
        var shown = (found || []).slice();
        // 已经选了的排在最前面
        var picked = docs.filter(function (d) { return sc.docs.indexOf(d.id) >= 0; });
        shown = picked.concat(shown.filter(function (d) { return sc.docs.indexOf(d.id) < 0; }));
        if (!shown.length) { list.appendChild(h('p', { class: 'muted small dp-empty', text: docs.length ? '没找到。换个词试试。' : '资料库里还没有文件。' })); return; }
        shown.forEach(function (d) {
          var on = sc.docs.indexOf(d.id) >= 0;
          list.appendChild(h('button', { class: 'menu-item scope-item dp-item' + (on ? ' is-checked' : ''), type: 'button', role: 'menuitemcheckbox',
            'aria-checked': on ? 'true' : 'false', on: { click: function (e) {
              var idx = Array.prototype.indexOf.call(list.querySelectorAll('.menu-item'), e.currentTarget);
              var cur = getScope(which);
              cur.docs = toggleIn(cur.docs, d.id);
              S.docNames[d.id] = d.title || fileName(d.path);
              return Promise.resolve(setScope(which, cur, true)).then(function () {
                draw();
                var again = list.querySelectorAll('.menu-item')[idx];
                if (again) again.focus();
              });
            } } },
            h('span', { class: 'scope-check', 'aria-hidden': 'true' }, on ? icon('check', 12) : null),
            h('span', { class: 'mi-label', text: d.title || fileName(d.path) }),
            h('span', { class: 'mi-desc', text: [d.library, summaryLine(d, 60)].filter(Boolean).join(' · ') })));
        });
      }
      q.addEventListener('input', function () { search(); });
      q.addEventListener('keydown', function (e) {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'Enter') { e.preventDefault(); var f = list.querySelector('.menu-item'); if (f) f.click(); }
      });
      m.appendChild(h('div', { class: 'menu-caption', text: '只在这几份文件里找' }));
      m.appendChild(q);
      m.appendChild(list);
      m.appendChild(h('div', { class: 'dp-foot' },
        h('span', { class: 'small muted', text: '上下键选，回车勾上' }),
        h('button', { class: 'menu-item dp-done', type: 'button', text: '好了', on: { click: function () { closeMenus(true); } } })));
      loadAllDocs().then(function (all) { docs = all; return search(); });
      setTimeout(function () { q.focus(); }, 0);
    });
  }

  /* ---------- @ 引用工作区文件，# 限定知识库范围 ---------- */

  var HP = { which: null, tok: null, pending: {}, rows: [], sel: 0, off: {}, docs: null, at: 0, my: 0 };

  function fileSearchNotice(data, count) {
    if (data.incomplete || (data.truncated && !count)) {
      return '搜索范围有限，' + (count ? '结果可能不全。' : '暂未搜到。') + '请进入子目录或输入完整相对路径。';
    }
    return data.truncated ? '仅显示部分结果，请补充文件名或进入子目录。' : '';
  }

  function hashUpdate(which) {
    var input = composerFor(which).input;
    if (!input) return;
    var usable = S.mode === 'hspace' && !S.libsMissing && scopeV2() && scopeLibs().length &&
      (which === 'home' || (S.view && S.sid && (S.view.mode === 'hspace' || !S.view.mode)));
    var active = !parseSlash(input.value) && document.activeElement === input;
    var tok = active && S.wsId ? workspaceQuery(input.value, input.selectionStart) : null;
    if (!tok && active && usable) tok = hashQuery(input.value, input.selectionStart);
    if (HP.pending[which] && HP.pending[which].value !== input.value) HP.pending[which] = null;
    if (!tok) { HP.off[which] = null; if (HP.which === which) closeHash(); return; }
    if (HP.off[which] === tok.start) return;       // 按过 Esc：本次引用当普通文字
    HP.which = which;
    HP.tok = tok;
    HP.notice = '';
    var my = ++HP.my;
    clearTimeout(HP.timer);
    HP.note = '';
    HP.rows = [];
    HP.sel = 0;
    if (tok.workspace) {
      HP.pending[which] = { value: input.value, end: tok.end };
      if (tok.blocked) {
        HP.loading = false;
        HP.note = '请用工作区内的普通文件名或相对路径。按 Esc 可保留为文字。';
        drawHash();
        return;
      }
      var wid = S.wsId, split = tok.q.lastIndexOf('/'), base = tok.q.slice(0, split + 1);
      var term = tok.q.slice(split + 1);
      HP.loading = true;
      drawHash(true);
      // 输入文件名可搜子目录。空查询浏览当前目录，连续键入只发最后一个请求。
      HP.timer = setTimeout(function () {
        if (my !== HP.my || wid !== S.wsId) return;
        api('GET', apiUrl('/api/files', { workspace: wid, path: base || '.', suggest: '1', q: term })).then(function (data) {
          if (my !== HP.my || wid !== S.wsId || HP.which !== which) return;
          HP.rows = (data.items || []).slice(0, 12).map(function (item) {
            var path = item.path || base + item.name;
            var parent = path.indexOf('/') >= 0 ? path.slice(0, path.lastIndexOf('/')) : '工作区根目录';
            return { id: path, path: path, title: item.name, dir: item.dir, size: item.size, ws: wid,
              library: parent + ' · ' + (item.dir ? '进入文件夹' : formatSize(item.size)) };
          });
          HP.notice = fileSearchNotice(data, HP.rows.length);
          HP.loading = false;
          drawHash();
        }, function () {
          if (my !== HP.my || wid !== S.wsId || HP.which !== which) return;
          HP.loading = false;
          HP.note = '无法打开这个目录，请重新选择。';
          drawHash();
        });
      }, 100);
      return;
    }
    HP.loading = false;
    var draw = function () {
      if (my !== HP.my || HP.which !== which) return;
      findDocs(tok.q, 8, HP.docs || []).then(function (rows) {
        if (my !== HP.my || HP.which !== which) return;
        HP.rows = rows;
        if (HP.sel >= HP.rows.length) HP.sel = 0;
        drawHash();
      });
    };
    if (HP.docs && Date.now() - HP.at < 60000) draw();
    else {
      HP.rows = []; drawHash(true);
      loadAllDocs().then(function (all) { HP.docs = all; HP.at = Date.now(); draw(); });
    }
  }

  function hashRowId(i) { return 'hash-opt-' + i; }

  function selectHash(index, scroll) {
    var prev = $(hashRowId(HP.sel)), row = $(hashRowId(index));
    if (!row || !HP.which) return;
    if (prev) { prev.classList.remove('is-sel'); prev.setAttribute('aria-selected', 'false'); }
    HP.sel = index;
    row.classList.add('is-sel');
    row.setAttribute('aria-selected', 'true');
    composerFor(HP.which).input.setAttribute('aria-activedescendant', row.id);
    if (scroll) row.scrollIntoView({ block: 'nearest' });
  }

  function drawHash(loading) {
    var menu = $('hash-menu'), which = HP.which, input = which ? composerFor(which).input : null;
    if (!menu || !input) return;
    clear(menu);
    var local = HP.tok && HP.tok.workspace;
    menu.appendChild(h('div', { class: 'slash-group', role: 'presentation',
      text: local ? '@ 引用工作区文件 · ' + ((ws() || {}).name || '') + ' · 不上传副本' : '选一份文件：只在它里面找' }));
    if (loading) menu.appendChild(h('div', { class: 'slash-item slash-info', role: 'presentation' }, h('span', { class: 'slash-desc', text: '正在读取文件列表…' })));
    else if (!HP.rows.length) menu.appendChild(h('div', { class: 'slash-item slash-info', role: 'presentation' },
      h('span', { class: 'slash-desc', text: local ? HP.note || HP.notice || '没有匹配的文件。按 Esc 关闭，@ 作为普通文字。'
        : HP.tok && HP.tok.q ? '没有叫「' + HP.tok.q + '」的文件。Esc 关掉，# 当普通文字' : '资料库里还没有文件' })));
    var picked = local ? S.files[which].map(function (f) { return f.path; }) : getScope(which).docs;
    HP.rows.forEach(function (d, i) {
      var sel = i === HP.sel;
      menu.appendChild(h('div', { class: 'slash-item slash-opt' + (sel ? ' is-sel' : '') + (picked.indexOf(d.id) >= 0 ? ' is-current' : ''),
        id: hashRowId(i), role: 'option', title: local ? d.path : null, 'aria-selected': sel ? 'true' : 'false',
        on: { mousedown: function (e) { e.preventDefault(); }, click: function () { HP.sel = i; return hashConfirm(which); },
              mousemove: function () { if (HP.sel !== i) selectHash(i, false); } } },
        h('span', { class: 'slash-name' }, local ? icon(d.dir ? 'folder' : 'file', 15) : null, h('span', { text: d.title || fileName(d.path) }), picked.indexOf(d.id) >= 0 ? h('span', { class: 'slash-alias', text: '已选' }) : null),
        h('span', { class: 'slash-desc', text: [d.library, summaryLine(d, 50)].filter(Boolean).join(' · ') })));
    });
    menu.appendChild(h('div', { class: 'slash-foot', role: 'presentation',
      text: local && !HP.rows.length ? 'Esc 关闭' : (local ? HP.notice : '') + '↑ ↓ 选择，回车或 Tab 确认，Esc 关闭' }));
    menu.hidden = false;
    menu.scrollTop = 0;
    input.setAttribute('aria-expanded', 'true');
    input.setAttribute('aria-controls', 'hash-menu');
    if (HP.rows.length) input.setAttribute('aria-activedescendant', hashRowId(HP.sel)); else input.removeAttribute('aria-activedescendant');
    placeSlash(menu, which);
  }

  function closeHash() {
    var menu = $('hash-menu'), which = HP.which;
    clearTimeout(HP.timer); HP.my++; HP.loading = false;
    HP.which = null; HP.tok = null; HP.rows = []; HP.sel = 0;
    if (menu && !menu.hidden) { menu.hidden = true; clear(menu); }
    var input = which ? composerFor(which).input : null;
    if (input) { input.setAttribute('aria-expanded', 'false'); input.setAttribute('aria-controls', 'slash-menu'); input.removeAttribute('aria-activedescendant'); }
  }

  /** 输入框上的按键（# 菜单开着时）。返回 true 表示处理了。输入法组字时一律不管。 */
  function hashKey(which, e) {
    if (HP.which !== which || e.isComposing || e.keyCode === 229) return false;
    var k = e.key;
    if (!e.shiftKey && (k === 'Enter' || k === 'Tab') && HP.tok.workspace && !HP.rows.length) {
      e.preventDefault();
      return true;
    }
    if (k === 'Escape') { e.preventDefault(); e.stopPropagation(); HP.pending[which] = null; HP.off[which] = HP.tok ? HP.tok.start : -1; closeHash(); return true; }
    if ((k === 'ArrowDown' || k === 'ArrowUp') && HP.rows.length) {
      e.preventDefault();
      selectHash((HP.sel + (k === 'ArrowDown' ? 1 : HP.rows.length - 1)) % HP.rows.length, true);
      return true;
    }
    if (((k === 'Enter' && !e.shiftKey) || (k === 'Tab' && !e.shiftKey)) && HP.rows.length) {
      e.preventDefault();
      var r = hashConfirm(which);
      if (r && typeof r.then === 'function') r.then(null, report);
      return true;
    }
    return false;
  }

  // 先对整个选择去重、检查上限，避免部分成功后用户误以为全部已添加。
  function addReferences(which, rows) {
    var files = S.files[which], paths = new Set(files.map(function (f) { return f.path; })), add = [];
    rows.forEach(function (row) {
      if (paths.has(row.path)) return;
      paths.add(row.path);
      add.push({ id: ++fileSeq, name: fileName(row.path), size: row.size, state: 'done', path: row.path, ws: S.wsId, reference: true });
    });
    if (files.length + add.length > MAX_FILES) { toast('一次最多附 20 份文件。'); return false; }
    add.forEach(function (slot) { files.push(slot); });
    renderFiles(which);
    return true;
  }

  /** @ 选择工作区文件，# 选择知识库资料。 */
  function hashConfirm(which) {
    var d = HP.rows[HP.sel], input = composerFor(which).input;
    if (!d || !input) return;
    var local = HP.tok.workspace;
    if (local) {
      var now = workspaceQuery(input.value, input.selectionStart);
      if (d.ws !== S.wsId || !now || now.start !== HP.tok.start || now.q !== HP.tok.q) { closeHash(); return; }
      if (d.dir) {
        input.setRangeText('@' + d.path + '/', HP.tok.start, HP.tok.end, 'end');
        input.dispatchEvent(new Event('input', { bubbles: true }));
        return;
      }
      if (!addReferences(which, [d])) return;
      HP.pending[which] = null;
    }
    var res = dropHashToken(input.value, HP.tok);
    closeHash();
    input.value = res.value;
    try { input.focus(); input.setSelectionRange(res.caret, res.caret); } catch (e) { /* 忽略 */ }
    if (which !== 'home') autosize(input);
    updateSendBtn(which);
    if (local) return;
    S.docNames[d.id] = d.title || fileName(d.path);
    var cur = getScope(which);
    if (cur.docs.indexOf(d.id) >= 0) return;
    cur.docs = cur.docs.concat([d.id]);
    return setScope(which, cur, true);
  }

  /** 新建资料库：先弹系统的选择文件夹窗口，选好后用文件夹名建库并开始收录，去它的详情页。
   *  这台电脑弹不了窗口时去知识库页，用手填路径的表单。 */
  function newLibraryFlow(name) {
    if (S.picking) { toast('选择文件夹的窗口已经开着了。没看到的话，它可能在浏览器后面。', 'info'); return; }
    if (S.noPicker) { S.kbNewOpen = true; go('#/kb'); return; }
    S.picking = true;
    if (S.route === 'home') renderHomeKb();
    var note = pickNote('请在弹出的窗口里选择放资料的文件夹…（没看到的话，它可能在浏览器后面）');
    function done() { S.picking = false; note(); if (S.route === 'home') renderHomeKb(); }
    return api('POST', '/api/pick_folder', {}).then(function (d) {
      done();
      if (!d || d.supported === false) { S.noPicker = true; S.kbNewOpen = true; go('#/kb'); return; }
      if (!d.path) return;
      return createLibrary(str(name).trim() || str(d.name) || fileName(str(d.path).replace(/[\\\/]+$/, '')), str(d.path));
    }, function (e) {
      done();
      if (e && e.status === 409) { toast('选择文件夹的窗口已经开着了。', 'info'); return; }
      if (e && (e.missing || e.status === 404)) { S.noPicker = true; S.kbNewOpen = true; go('#/kb'); return; }
      throw e;
    });
  }

  function createLibrary(name, path) {
    return api('POST', '/api/libraries', { name: str(name).slice(0, 60) || '资料库' }).then(function (lib) {
      lib = lib && lib.library ? lib.library : lib;
      if (!lib || !lib.id) throw new Error('资料库没有建起来，请再试一次。');
      var next = path ? api('POST', '/api/libraries/' + encodeURIComponent(lib.id) + '/sources', { path: path }) : Promise.resolve();
      return next.then(function () {
        return loadLibrariesFresh().then(function () {
          toast(path ? '已建好「' + (lib.name || name) + '」，正在收录。' : '已建好「' + (lib.name || name) + '」。', 'info');
          go('#/kb/' + encodeURIComponent(lib.id));
        });
      });
    });
  }

  function loadLibrariesFresh() { libsReq = null; return loadLibraries(); }

  /* ---------------- 深入研究开关 ---------------- */

  function renderDeep() {
    ['home', 'composer'].forEach(function (which) {
      var b = $(which + '-deep');
      if (!b) return;
      var on = S.mode === 'hspace' && (which === 'home' || !S.view || S.view.mode === 'hspace' || !S.view.mode);
      b.hidden = !on;
      if (!on) { S.deep[which] = false; return; }
      b.setAttribute('aria-pressed', S.deep[which] ? 'true' : 'false');
      b.classList.toggle('is-on', !!S.deep[which]);
      b.title = S.deep[which] ? '深入研究：开着。这一条会拆成小问题、多种问法查，写成有结构的回答。再点关掉'
        : '深入研究：拆成小问题、多种问法查，写成有结构的回答。只对下一条消息有效';
    });
  }

  /* ---------------- 出处标签和提示 ---------------- */

  /** 在渲染好的回答里，把确实存在的 [n] 换成出处标签。代码、链接里的不动。返回标出来的编号。 */
  function decorateCites(md, v, g) {
    var hits = (v && v.hits) || {};
    if (!Object.keys(hits).length) return;
    function has(n) { return !!hits[n]; }
    var walker = document.createTreeWalker(md, 4, null);   // 4 = NodeFilter.SHOW_TEXT
    var nodes = [], node;
    while ((node = walker.nextNode())) {
      if (!/\[\d/.test(node.nodeValue)) continue;
      var p = node.parentNode;
      if (p && p.closest && p.closest('code, pre, a')) continue;
      nodes.push(node);
    }
    nodes.forEach(function (tn) {
      var parts = splitCites(tn.nodeValue, has);
      if (parts.length === 1 && parts[0].text != null) return;
      var frag = document.createDocumentFragment();
      parts.forEach(function (pt) {
        if (pt.text != null) { frag.appendChild(document.createTextNode(pt.text)); return; }
        var grp = h('span', { class: 'cites' });
        pt.cite.forEach(function (n) { grp.appendChild(citeChip(n, hits[n], citeWarn(g, n))); });
        frag.appendChild(grp);
      });
      tn.parentNode.replaceChild(frag, tn);
    });
  }

  function citeChip(n, hit, warn) {
    var b = h('button', { class: 'cite' + (warn ? ' has-warn' : '') + (hit.superseded ? ' is-old' : '') + (hit.standard ? ' is-std' : ''),
      type: 'button', 'data-n': String(n), 'data-fk': 'cite' + n,
      'aria-label': '出处 ' + n + '：' + hitWhere(hit) + (warn ? '。' + warn : '') + '。点开看原文',
      on: { click: function (e) { e.preventDefault(); hideTip(); openSources(n); } } },
      String(n), warn ? h('span', { class: 'cite-dot', 'aria-hidden': 'true' }) : null);
    b.addEventListener('mouseenter', function () { showTip(b, hit, warn); });
    b.addEventListener('focus', function () { showTip(b, hit, warn); });
    b.addEventListener('mouseleave', hideTip);
    b.addEventListener('blur', hideTip);
    return b;
  }

  function showTip(anchor, hit, warn) {
    var tip = $('cite-tip');
    if (!tip || !hit) return;
    clear(tip);
    tip.appendChild(h('span', { class: 'ct-title', text: hit.title }));
    var loc = [hit.loc || hit.heading, hit.library].filter(Boolean).join(' · ');
    if (loc) tip.appendChild(h('span', { class: 'ct-loc', text: loc }));
    var badges = hitBadges(hit);
    if (badges.length || hit.superseded) {
      tip.appendChild(h('span', { class: 'ct-badges' }, badges.map(function (b) { return h('span', { class: 'kb-badge tone-' + (b.tone || 'plain'), text: b.text }); }),
        hit.superseded ? h('span', { class: 'ct-newer', text: newerText(hit) }) : null));
    }
    if (warn) tip.appendChild(h('span', { class: 'ct-warn', text: warn }));
    tip.hidden = false;
    var r = anchor.getBoundingClientRect(), th = tip.offsetHeight, tw = tip.offsetWidth;
    var vw = window.innerWidth || 1200;
    var top = r.top - th - 8;
    if (top < 8) top = r.bottom + 8;
    tip.style.top = top + 'px';
    tip.style.left = Math.max(8, Math.min(r.left + r.width / 2 - tw / 2, vw - tw - 8)) + 'px';
    anchor.setAttribute('aria-describedby', 'cite-tip');
  }

  function hideTip() {
    var tip = $('cite-tip');
    if (tip) tip.hidden = true;
  }

  /** 回答下面那一行："依据 3 处资料 · 有 1 个数字没对上"。依据那段可以点，打开来源面板。 */
  function basisLine(parts, nums) {
    var line = h('div', { class: 'basis' });
    parts.forEach(function (p, i) {
      if (i) line.appendChild(h('span', { class: 'basis-sep', 'aria-hidden': 'true', text: '·' }));
      if (i === 0 && nums.length) {
        line.appendChild(h('button', { class: 'basis-src', type: 'button', 'data-fk': 'basis', title: '在右边看这几处原文',
          on: { click: function () { openSources(nums[0]); } } }, icon('book', 13), h('span', { text: p.text })));
      } else {
        line.appendChild(h('span', { class: 'basis-part' + (p.tone ? ' is-' + p.tone : '') },
          p.tone === 'warn' ? h('span', { class: 'basis-dot', 'aria-hidden': 'true' }) : null, p.text));
      }
    });
    return line;
  }

  /* ---------------- 反馈（赞、踩、记成标准答案） ---------------- */

  var FB = { missing: false, ui: {} };    // ui：回答序号 → {open, busy, text}

  function questionFor(v, it) {
    var idx = v.items.indexOf(it), q = '';
    for (var i = idx - 1; i >= 0; i--) if (v.items[i].kind === 'user') { q = v.items[i].text; break; }
    return q;
  }

  function rate(v, it, rating) {
    if (FB.missing || !it.seq) return;
    var sid = v.sid, seq = it.seq;
    var old = v.feedback[seq] || null;
    var cur = old ? old.rating : null;
    var next = cur === rating ? null : rating;
    v.feedback[seq] = { rating: next, note: old ? old.note : '' };
    var ui = FB.ui[seq] || (FB.ui[seq] = { open: false, busy: false, text: '' });
    ui.open = next === 'down';
    rerender();
    if (next === 'down') setTimeout(function () { var t = document.querySelector('[data-fb-note="' + seq + '"]'); if (t) t.focus(); }, 0);
    return api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/feedback', { seq: seq, rating: next }).then(null, function (e) {
      if (S.view && S.view.sid === sid) { v.feedback[seq] = old; ui.open = false; rerender(); }
      if (e && (e.missing || e.status === 404 || e.status === 405)) { FB.missing = true; rerender(); return; }   // 老后端：不显示
      throw e;
    });
  }

  function sendNote(v, it, asStandard) {
    var ui = FB.ui[it.seq];
    if (!ui) return;
    var text = str(ui.text).trim();
    if (!text) { toast('先写一下正确的答案是什么。', 'info'); return; }
    ui.busy = true;
    rerender();
    var sid = v.sid, seq = it.seq;
    var p = api('POST', '/api/sessions/' + encodeURIComponent(sid) + '/feedback', { seq: seq, rating: 'down', note: text });
    if (asStandard) {
      p = p.then(function () {
        return api('POST', '/api/kb/answers', { question: questionFor(v, it), answer: text, session_id: sid, seq: seq });
      });
    }
    return p.then(function () {
      ui.busy = false; ui.open = false;
      v.feedback[seq] = { rating: 'down', note: text };
      rerender();
      toast(asStandard ? '记成标准答案了。下次同样的问题按它回答。' : '反馈记下了。', 'info');
    }, function (e) {
      ui.busy = false;
      rerender();
      if (e && (e.missing || e.status === 404)) throw new Error('程序还不支持记标准答案，先只记下了反馈。');
      throw e;
    });
  }

  function feedbackButtons(v, it) {
    if (FB.missing || !it.seq) return null;
    var fb = v.feedback[it.seq] || {}, r = fb.rating;
    return [
      h('button', { class: 'msg-act fb-btn' + (r === 'up' ? ' is-on' : ''), type: 'button', 'data-fk': 'up',
        'aria-pressed': r === 'up' ? 'true' : 'false', title: r === 'up' ? '取消"有用"' : '这条回答有用', 'aria-label': '有用',
        on: { click: function () { return rate(v, it, 'up'); } } }, icon('thumbUp', 14)),
      h('button', { class: 'msg-act fb-btn' + (r === 'down' ? ' is-on' : ''), type: 'button', 'data-fk': 'down',
        'aria-pressed': r === 'down' ? 'true' : 'false', title: r === 'down' ? '取消"不对"' : '这条回答不对', 'aria-label': '不对',
        on: { click: function () { return rate(v, it, 'down'); } } }, icon('thumbDown', 14))
    ];
  }

  function feedbackBox(v, it) {
    var ui = FB.ui[it.seq];
    if (FB.missing || !ui || !ui.open) return null;
    var ta = h('textarea', { class: 'fb-note', rows: 3, placeholder: '正确的答案是……', 'aria-label': '正确的答案是', 'data-fb-note': String(it.seq),
      value: ui.text, disabled: ui.busy });
    ta.addEventListener('input', function () { ui.text = ta.value; });
    return h('div', { class: 'fb-box' }, h('p', { class: 'fb-hint', text: '哪里不对？写下正确的答案。记成标准答案后，下次同样的问题按它回答。' }), ta,
      h('div', { class: 'fb-actions' },
        h('button', { class: 'btn btn-primary btn-sm', type: 'button', 'data-fk': 'std', disabled: ui.busy, text: '记成标准答案',
          title: '下次有人问同样的问题，按这个回答', on: { click: function () { return sendNote(v, it, true); } } }),
        h('button', { class: 'btn btn-sm', type: 'button', 'data-fk': 'note', disabled: ui.busy, text: '只记下反馈',
          on: { click: function () { return sendNote(v, it, false); } } }),
        h('button', { class: 'btn btn-ghost btn-sm', type: 'button', 'data-fk': 'cancel', disabled: ui.busy, text: '算了',
          on: { click: function () { ui.open = false; rerender(); } } })));
  }

  /* ---------------- 来源面板 ---------------- */

  /** 来源面板里要列的：引用过的；一个都没引用时列这个对话检索到的全部。 */
  function sourceList(v) {
    var cited = citedSources(v);
    if (cited.length) return { list: cited, cited: true };
    var hits = v.hits || {};
    return { list: Object.keys(hits).map(Number).sort(function (a, b) { return a - b; }).map(function (n) { return hits[n]; }), cited: false };
  }

  function allWarn(v, n) {
    var out = [];
    Object.keys(v.grounding || {}).forEach(function (k) {
      var m = v.grounding[k].missing[n];
      (m || []).forEach(function (x) { if (out.indexOf(x) < 0) out.push(x); });
    });
    return out;
  }

  function openSources(n) {
    S.srcFocus = n || 0;
    S.preview = null;
    if (!isWide()) { document.body.classList.add('show-right'); syncScrim(); }
    else if (!S.rightOpen) { slideColumns(); S.rightOpen = true; applyRight(); }
    S.rightSig = null;
    if (S.view) renderTask();
    var el = n ? $('src-' + n) : null;
    if (el) {
      try { el.scrollIntoView({ block: 'nearest', behavior: reducedMotion() ? 'auto' : 'smooth' }); } catch (e) { el.scrollIntoView(); }
      try { el.focus({ preventScroll: true }); } catch (e2) { el.focus(); }
    }
  }

  function kbFileUrl(docId) {
    return apiUrl('/api/kb/docs/' + encodeURIComponent(docId) + '/file', { t: S.token });
  }

  function badgeEls(hit) {
    return hitBadges(hit).map(function (b) { return h('span', { class: 'kb-badge tone-' + (b.tone || 'plain'), text: b.text }); });
  }

  function renderSources(box, v) {
    var sl = sourceList(v);
    clear(box);
    if (!sl.cited) box.appendChild(h('p', { class: 'rp-empty src-note', text: '回答里还没有引用。下面是这个对话检索到的片段。' }));
    var ol = h('ol', { class: 'src-list' });
    sl.list.forEach(function (hit) {
      var miss = allWarn(v, hit.n);
      var focus = hit.n === S.srcFocus;
      ol.appendChild(h('li', { class: 'src' + (focus ? ' is-focus' : '') + (hit.superseded ? ' is-old' : ''), id: 'src-' + hit.n, tabindex: '-1' },
        h('div', { class: 'src-head' },
          h('span', { class: 'src-n', text: String(hit.n) }),
          h('span', { class: 'src-title', text: hit.title })),
        h('div', { class: 'src-loc' }, [hit.loc || hit.heading, hit.library].filter(Boolean).join(' · '), badgeEls(hit)),
        hit.superseded ? h('div', { class: 'src-newer', text: newerText(hit) }) : null,
        hit.text ? h('blockquote', { class: 'src-text', text: clip(hit.text.replace(/\s+\n/g, '\n'), 360) }) : null,
        miss.length ? h('div', { class: 'src-warn' }, h('span', { class: 'basis-dot', 'aria-hidden': 'true' }), '这个数字在出处里没找到：' + miss.join('、')) : null,
        h('div', { class: 'src-foot' },
          hit.via ? h('span', { class: 'src-via', title: hit.score != null ? '分数 ' + hit.score.toFixed(3) : null, text: '靠' + viaLabel(hit.via) + '找到' }) : null,
          h('span', { class: 'src-acts' },
            hit.part_id ? h('button', { class: 'src-act', type: 'button', text: '看整节', on: { click: function () { return openPart(hit); } } }) : null,
            hit.doc_id ? h('a', { class: 'src-act', href: kbFileUrl(hit.doc_id), target: '_blank', rel: 'noopener', text: '打开文件' }) : null))));
    });
    box.appendChild(ol);
  }

  /** 看整节：在右栏里显示这个片段所在的整节，片段本身标出来。 */
  function openPart(hit) {
    S.preview = { kind: 'part', hit: hit, loading: true, data: null, error: '' };
    if (!isWide()) { document.body.classList.add('show-right'); syncScrim(); }
    else if (!S.rightOpen) { slideColumns(); S.rightOpen = true; applyRight(); }
    renderPreview();
    if (S.view) renderTask();
    var want = S.preview;
    return api('GET', '/api/kb/parts/' + encodeURIComponent(hit.part_id)).then(function (d) {
      if (S.preview !== want) return;
      want.loading = false; want.data = d || {};
      renderPreview();
    }, function (e) {
      if (S.preview !== want) return;
      want.loading = false; want.error = (e && e.message) || '没有读到这一节。';
      renderPreview();
    });
  }

  /** GET /api/kb/parts/<id> 的返回 → {heading, loc, text}。形状认几种：{part, section} / {section_text} / {text}。 */
  function partSection(d, hit) {
    d = d && typeof d === 'object' ? d : {};
    var sec = d.section && typeof d.section === 'object' ? d.section : d.parent && typeof d.parent === 'object' ? d.parent : {};
    var part = d.part && typeof d.part === 'object' ? d.part : d;
    return { heading: str(sec.heading || part.heading || hit.heading), loc: str(sec.loc || part.loc || hit.loc),
             text: str(sec.text || d.section_text || part.text || hit.text), title: str(part.title || d.title || hit.title) };
  }

  function renderPartPreview(pv, p) {
    var hit = p.hit;
    pv.appendChild(h('div', { class: 'pv-head' },
      h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '返回来源', on: { click: closePreview } }),
      hit.doc_id ? h('a', { class: 'btn btn-sm', href: kbFileUrl(hit.doc_id), target: '_blank', rel: 'noopener', text: '打开文件' }) : null));
    var sec = partSection(p.data, hit);
    pv.appendChild(h('div', { class: 'pv-title' }, h('span', { class: 'src-n', text: String(hit.n || '') }), h('span', { class: 'pv-name', text: sec.title })));
    pv.appendChild(h('div', { class: 'pv-path' }, [sec.loc, sec.heading !== sec.loc ? sec.heading : ''].filter(Boolean).join(' · '), badgeEls(hit)));
    if (hit.superseded) pv.appendChild(h('div', { class: 'src-newer', text: newerText(hit) }));
    if (p.loading) { pv.appendChild(h('p', { class: 'muted', text: '正在读取…' })); return; }
    if (p.error) { pv.appendChild(h('p', { class: 'form-error', text: p.error })); return; }
    var text = sec.text, frag = str(hit.text).trim(), body = h('div', { class: 'pv-text pv-section' });
    var at = frag ? text.indexOf(frag) : -1;
    if (at >= 0) {
      body.appendChild(document.createTextNode(text.slice(0, at)));
      body.appendChild(h('mark', { class: 'pv-hit', text: frag }));
      body.appendChild(document.createTextNode(text.slice(at + frag.length)));
    } else body.textContent = text || '这一节没有文字。';
    pv.appendChild(body);
    if (at >= 0) setTimeout(function () { var m = pv.querySelector('.pv-hit'); if (m && m.scrollIntoView) m.scrollIntoView({ block: 'center' }); }, 0);
  }

  /** 检索步骤展开后：找到的片段，每条一行（编号、标题、出处），点了在来源面板里看。 */
  function kbHitList(nums) {
    var hits = (S.view && S.view.hits) || {};
    var ol = h('ol', { class: 'kb-hitlist' });
    nums.forEach(function (n) {
      var hit = hits[n];
      if (!hit) return;
      ol.appendChild(h('li', {},
        h('button', { class: 'kb-hit', type: 'button', title: '在右边看原文', on: { click: function () { openSources(n); } } },
          h('span', { class: 'src-n', text: String(n) }),
          h('span', { class: 'kb-hit-title', text: hit.title }),
          h('span', { class: 'kb-hit-loc', text: hit.loc || hit.heading }), badgeEls(hit))));
    });
    return ol;
  }

  /* ---------------- 知识库页（有两种模式的新后端才有；老后端是原来的"资料"页） ---------------- */

  function pageLibraries(body, alive, libId) {
    if (!S.modes.length) return pageKb(body, alive);
    S.kbLive = null;
    if (libId) return pageLibrary(body, alive, libId);
    var answersP = api('GET', '/api/kb/answers').then(function (d) { return { list: asList(d, 'answers') }; }, function (e) {
      return { missing: !!(e && (e.missing || e.status === 404 || e.status === 405)), error: e };
    });
    // 第 4 节的两栏：老后端没有接口（404 / 405）就不显示
    var gapsP = api('GET', apiUrl('/api/kb/gaps', { status: 'open' })).then(function (d) { return { list: normGaps(d) }; }, missingOr);
    var evalP = api('GET', '/api/kb/eval').then(function (d) { return { data: normEval(d) }; }, missingOr);
    return Promise.all([loadLibrariesFresh(), answersP, gapsP, evalP, loadShared()]).then(function (res) {
      if (!alive()) return;
      clear(body);
      if (S.libsMissing) { body.appendChild(emptyRow('程序还没有资料库功能。更新后再来。')); return; }
      body.appendChild(kbSearchSection());
      var libSec = libListSection(body, alive);
      body.appendChild(libSec);
      if (!res[2].missing) body.appendChild(gapsSection(res[2].list || [], res[2].error));
      if (!res[1].missing) body.appendChild(answersSection(res[1].list || [], res[1].error));
      if (!res[3].missing) body.appendChild(evalSection(res[3].data || { items: [], runs: [] }, res[3].error));
      // 有资料库在收录：收进度事件；没有事件时每 3 秒查一次
      S.kbLive = function () { if (alive()) drawLibRows(); };
      pollWhile(alive, function () { return (S.libs || []).some(function (l) { return l.state === 'indexing'; }); }, function () {
        return loadLibrariesFresh().then(function () { if (alive()) drawLibRows(); });
      });
      function drawLibRows() { var box = libSec.querySelector('.lib-list'); if (box) fillLibList(box); }
    });
  }

  /** 请求失败：老后端没有这个接口 → {missing: true}（对应的部分不显示）；别的错 → {error}。 */
  function missingOr(e) {
    return { missing: !!(e && (e.missing || e.status === 404 || e.status === 405)), error: e };
  }

  /** cond() 为真时每 3 秒做一次 fn（最近 4 秒内收到过进度事件就跳过这一次），页面换掉就停。 */
  function pollWhile(alive, cond, fn) {
    function tick() {
      if (!alive()) return;
      if (!cond()) { setTimeout(tick, 6000); return; }
      var p = Date.now() - S.lastKbEvent < 4000 ? Promise.resolve() : Promise.resolve(fn()).then(null, function () {});
      p.then(function () { setTimeout(tick, 3000); });
    }
    setTimeout(tick, 3000);
  }

  function libStatePill(lib) {
    var st = libraryStateText(lib);
    return h('span', { class: 'lib-state tone-' + st.tone }, h('span', { class: 'lib-dot', 'aria-hidden': 'true' }), st.text);
  }

  function progressBar(lib) {
    var p = lib.progress || {};
    if (lib.state !== 'indexing') return null;
    var pct = p.total ? Math.round(Math.min(1, (p.done + p.failed) / p.total) * 100) : 0;
    return h('div', { class: 'lib-progress' + (p.total ? '' : ' is-unknown'), role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100',
      'aria-valuenow': p.total ? String(pct) : null, 'aria-label': '收录进度' },
      h('span', { class: 'lib-progress-fill', style: 'width:' + (p.total ? pct : 30) + '%' }));
  }

  function syncedText(lib) {
    var t = lib.synced || lib.updated;
    return typeof t === 'number' && t > 0 ? (lib.synced ? '上次同步 ' : '更新于 ') + relativeTime(t) : '';
  }

  /* ---------- 公司共享目录（第 5 节）：知识库页和设置页都用 ---------- */

  /** GET /api/shared → S.shared（normShared）；老后端没有这个接口时 S.shared = {missing: true}。不报错。 */
  function loadShared(force) {
    if (S.shared && !force && Date.now() - (S.sharedAt || 0) < 30000) return Promise.resolve(S.shared);
    return api(force === 'check' ? 'POST' : 'GET', force === 'check' ? '/api/shared/check' : '/api/shared').then(function (d) {
      S.shared = normShared(d); S.sharedAt = Date.now(); return S.shared;
    }, function (e) {
      if (e && (e.missing || e.status === 404 || e.status === 405)) { S.shared = { missing: true }; S.sharedAt = Date.now(); return S.shared; }
      if (force === 'check') throw e;
      return S.shared || { missing: true };
    });
  }

  function sharedLibOf(lib) {
    if (!lib || !lib.shared || !S.shared || !S.shared.libraries) return null;
    return S.shared.libraries.filter(function (x) { return x.id === lib.id; })[0] || null;
  }

  function libListSection(body, alive) {
    var sec = section('资料库', '每个资料库是一个或几个文件夹。Hspace 回答问题时从这里查，并标出处。');
    var head = sec.querySelector('.panel-title');
    var newBtn = h('button', { class: 'btn btn-sm', type: 'button', text: '新建资料库', 'aria-expanded': 'false' });
    var wrap = h('div', { class: 'panel-head' });
    sec.insertBefore(wrap, head);
    wrap.appendChild(head);
    wrap.appendChild(newBtn);
    var form = newLibraryForm(function () { newBtn.setAttribute('aria-expanded', 'false'); form.hidden = true; });
    form.hidden = !S.kbNewOpen;
    newBtn.setAttribute('aria-expanded', S.kbNewOpen ? 'true' : 'false');
    S.kbNewOpen = false;
    newBtn.addEventListener('click', function () {
      form.hidden = !form.hidden;
      newBtn.setAttribute('aria-expanded', form.hidden ? 'false' : 'true');
      if (!form.hidden) { var i = form.querySelector('input'); if (i) i.focus(); }
    });
    sec.appendChild(form);
    var list = h('div', { class: 'lib-list' });
    fillLibList(list);
    sec.appendChild(list);
    return sec;
  }

  function fillLibList(box) {
    clear(box);
    var libs = S.libs || [];
    if (!libs.length) {
      box.appendChild(h('div', { class: 'list-empty lib-empty' },
        h('p', { text: '还没有资料库。把放 SOP、制度、历年汇报的文件夹加进来，Hspace 就能照着回答。' }),
        h('button', { class: 'btn btn-primary', type: 'button', text: '添加一个放 SOP 的文件夹', on: { click: function () { return newLibraryFlow(''); } } })));
      return;
    }
    libs.forEach(function (lib) {
      var src = lib.sources.length ? lib.sources[0].path + (lib.sources.length > 1 ? ' 等 ' + lib.sources.length + ' 处' : '') : '还没有来源文件夹';
      var sl = sharedLibOf(lib);
      if (lib.shared) src = (S.shared && S.shared.name ? S.shared.name + ' 的' : '公司') + '共享资料库';
      box.appendChild(h('a', { class: 'lib-row' + (lib.enabled ? '' : ' is-off'), href: buildHash(S.mode, 'kb/' + encodeURIComponent(lib.id)) },
        h('span', { class: 'lib-main' },
          h('span', { class: 'lib-name' }, h('span', { text: lib.name }),
            lib.shared ? h('span', { class: 'kb-badge tone-co', title: '公司统一建的资料库，大家共用', text: '公司' }) : null,
            lib.shared && (sl || lib.version) ? h('span', { class: 'lib-ver', text: sl ? sharedLibText(sl) : '第 ' + lib.version + ' 版' }) : null),
          h('span', { class: 'lib-src' + (lib.shared ? '' : ' mono'), text: src })),
        h('span', { class: 'lib-meta' },
          h('span', { class: 'lib-count', text: groupNum(lib.docs) + ' 份 · ' + groupNum(lib.parts) + ' 段' }),
          syncedText(lib) ? h('span', { class: 'lib-synced', text: syncedText(lib) }) : null),
        !lib.enabled ? h('span', { class: 'lib-state tone-empty' }, h('span', { class: 'lib-dot', 'aria-hidden': 'true' }), '已停用')
          : sl && sl.state === 'updating' ? h('span', { class: 'lib-state tone-busy' }, h('span', { class: 'lib-dot', 'aria-hidden': 'true' }), '正在同步新版本')
          : libStatePill(lib),
        progressBar(lib) || (sl && sl.state === 'updating' ? h('div', { class: 'lib-progress is-unknown', role: 'progressbar', 'aria-label': '同步进度' },
          h('span', { class: 'lib-progress-fill', style: 'width:30%' })) : null)));
    });
  }

  /** 新建资料库：名字 + 选文件夹（系统窗口）；弹不了窗口时多一栏手填路径。 */
  function newLibraryForm(onDone) {
    var name = h('input', { type: 'text', maxlength: 60, placeholder: '例如：公司 SOP' });
    var path = h('input', { type: 'text', class: 'mono', placeholder: '例如：/Volumes/共享盘/制度  或  \\\\fileserver\\制度' });
    var pathField = field('文件夹路径', path, '在访达或资源管理器里右键文件夹，复制它的路径，粘贴到这里。');
    pathField.hidden = !S.noPicker;
    var form = inlineForm([field('叫什么', name, '不填就用文件夹的名字'), pathField], S.noPicker ? '建好并开始收录' : '选文件夹…', function () {
      if (S.noPicker) {
        var p = path.value.trim();
        if (!p) throw new Error('请填写文件夹路径。');
        return createLibrary(name.value.trim() || fileName(p.replace(/[\\\/]+$/, '')), p).then(onDone);
      }
      return Promise.resolve(newLibraryFlow(name.value.trim())).then(function () {
        if (S.noPicker) { pathField.hidden = false; var b = form.querySelector('button[type="submit"]'); if (b) b.textContent = '建好并开始收录'; }
      });
    });
    form.classList.add('lib-new');
    return form;
  }

  /** 检索测试：输入一句话，看找到了什么、是关键词还是语义找到的、分数。 */
  function kbSearchSection() {
    var sec = section('检索测试', '问一句，看看能从资料里找到什么。回答不准时先在这里试试。');
    var q = h('input', { type: 'search', placeholder: '例如：总监出差住宿标准', 'aria-label': '要检索的一句话' });
    var out = h('div', { class: 'kbt-out', 'aria-live': 'polite' });
    var form = h('form', { class: 'kbt-form', role: 'search' }, q, h('button', { class: 'btn', type: 'submit', text: '检索' }));
    var my = 0;
    form.addEventListener('submit', guard(function (e) {
      e.preventDefault();
      var text = q.value.trim();
      if (!text) { q.focus(); return; }
      var me = ++my;
      clear(out);
      out.appendChild(h('p', { class: 'muted small', text: '正在检索…' }));
      return api('POST', '/api/kb/search', { query: text }).then(function (d) {
        if (me !== my) return;
        drawKbTest(out, d || {});
      }, function (ex) {
        if (me !== my) return;
        clear(out);
        out.appendChild(h('p', { class: 'form-error', text: (ex && ex.message) || '没有查成。' }));
      });
    }));
    sec.appendChild(form);
    sec.appendChild(out);
    return sec;
  }

  function drawKbTest(out, d) {
    clear(out);
    var hits = (Array.isArray(d.hits) ? d.hits : []).map(normKbHit).filter(Boolean);
    var used = d.used && typeof d.used === 'object' ? d.used : {};
    var how = [used.keyword !== false ? '关键词' : '', used.vector ? '语义' : '', used.rerank ? '重排' : ''].filter(Boolean).join(' + ');
    out.appendChild(h('p', { class: 'kbt-sum' },
      hits.length ? '找到 ' + hits.length + ' 条' : '什么都没找到', how ? h('span', { class: 'muted', text: ' · 用了' + how }) : null,
      typeof d.ms === 'number' ? h('span', { class: 'muted', text: ' · ' + Math.round(d.ms) + ' 毫秒' }) : null,
      !used.vector && gate('semantic_search').ok === false ? h('span', { class: 'kbt-hint', text: gate('semantic_search').fallback || '' }) : null));
    var ol = h('ol', { class: 'kbt-list' });
    hits.forEach(function (hit, i) {
      var full = h('div', { class: 'kbt-full', hidden: true });
      ol.appendChild(h('li', { class: 'kbt-hit' },
        h('div', { class: 'kbt-head' },
          h('span', { class: 'kbt-rank mono', text: String(i + 1) }),
          h('span', { class: 'src-title', text: hit.title }),
          h('span', { class: 'src-loc', text: hit.loc || hit.heading }),
          badgeEls(hit),
          h('span', { class: 'kbt-right' },
            hit.via ? h('span', { class: 'src-via is-' + hit.via, text: viaLabel(hit.via) }) : null,
            hit.score != null ? h('span', { class: 'kbt-score mono', title: '分数', text: hit.score.toFixed(3) }) : null)),
        hit.library ? h('div', { class: 'kbt-lib small muted', text: hit.library + (hit.superseded ? ' · ' + newerText(hit) : '') }) : null,
        h('blockquote', { class: 'src-text', text: clip(hit.text, 400) }),
        h('div', { class: 'src-foot' }, h('span', { class: 'src-acts' },
          hit.part_id ? h('button', { class: 'src-act', type: 'button', text: '看整节', 'aria-expanded': 'false', on: { click: function (e) {
            var b = e.currentTarget;
            if (!full.hidden) { full.hidden = true; b.setAttribute('aria-expanded', 'false'); b.textContent = '看整节'; return; }
            b.setAttribute('aria-expanded', 'true'); b.textContent = '收起整节';
            full.hidden = false; full.textContent = '正在读取…';
            return api('GET', '/api/kb/parts/' + encodeURIComponent(hit.part_id)).then(function (x) {
              full.textContent = partSection(x, hit).text || '这一节没有文字。';
            }, function (ex) { full.textContent = (ex && ex.message) || '没有读到。'; });
          } } }) : null,
          hit.doc_id ? h('a', { class: 'src-act', href: kbFileUrl(hit.doc_id), target: '_blank', rel: 'noopener', text: '打开文件' }) : null)),
        full));
    });
    out.appendChild(ol);
  }

  /** 标准答案：点踩时记下的正确答案，也能手动加、改、删。 */
  function answersSection(list, err) {
    var sec = section('标准答案', '点"不对"时记下的正确答案，也可以在这里手动加。检索时排在最前，Hspace 以它为准。');
    var box = h('div', { class: 'ans-list' });
    var rows = (Array.isArray(list) ? list : []).filter(function (a) { return a && a.id; });
    function reload() {
      return api('GET', '/api/kb/answers').then(function (d) { rows = asList(d, 'answers').filter(function (a) { return a && a.id; }); draw(); });
    }
    box._reload = reload;
    function draw() {
      clear(box);
      if (err && !rows.length) box.appendChild(h('p', { class: 'form-error', text: (err && err.message) || '没有读到标准答案。' }));
      else if (!rows.length) box.appendChild(emptyRow('还没有。回答不对时点"不对"，写下正确答案，再点"记成标准答案"。'));
      rows.forEach(function (a) { box.appendChild(answerRow(a, reload)); });
    }
    draw();
    sec.appendChild(box);
    var q = h('textarea', { rows: 2, placeholder: '例如：总监去上海出差，住宿一晚最多报多少？' });
    var ans = h('textarea', { rows: 3, placeholder: '例如：一线城市每晚不超过 800 元（《差旅管理办法（2026 版）》4.2）。' });
    var add = inlineForm([field('问题', q), field('答案', ans)], '加上', function () {
      if (!q.value.trim() || !ans.value.trim()) throw new Error('问题和答案都要写。');
      return api('POST', '/api/kb/answers', { question: q.value.trim(), answer: ans.value.trim() }).then(function () {
        q.value = ''; ans.value = '';
        add.hidden = true; addBtn.hidden = false;
        toast('加上了。', 'info');
        return reload();
      });
    });
    add.hidden = true;
    var addBtn = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '手动加一条', on: { click: function () {
      add.hidden = false; addBtn.hidden = true; q.focus();
    } } });
    sec.appendChild(h('div', { class: 'form-actions' }, addBtn));
    sec.appendChild(add);
    return sec;
  }

  function answerRow(a, reload) {
    var row = h('div', { class: 'ans' });
    function view() {
      clear(row);
      append(row, [
        h('div', { class: 'ans-q', text: str(a.question) }),
        h('div', { class: 'ans-a', text: str(a.answer) }),
        h('div', { class: 'ans-foot' },
          h('span', { class: 'small muted ans-meta' },
            answerUseText(a) ? h('span', { class: 'ans-uses' + (a.hits > 0 ? ' is-used' : ''), title: a.last_hit ? '最近一次 ' + formatTime(a.last_hit) : null, text: answerUseText(a) }) : null,
            a.updated || a.created ? h('span', { text: '更新于 ' + shortDate(a.updated || a.created) }) : null),
          h('span', { class: 'ans-acts' },
            h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '改', on: { click: edit } }),
            h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删',
              on: { click: confirmThen('删掉这条标准答案？', function () {
                return api('DELETE', '/api/kb/answers/' + encodeURIComponent(a.id)).then(reload);
              }) } })))]);
    }
    function edit() {
      clear(row);
      var q = h('textarea', { rows: 2, value: str(a.question) }), an = h('textarea', { rows: 3, value: str(a.answer) });
      row.appendChild(inlineForm([field('问题', q), field('答案', an)], '保存', function () {
        return api('PATCH', '/api/kb/answers/' + encodeURIComponent(a.id), { question: q.value.trim(), answer: an.value.trim() }).then(function () {
          a.question = q.value.trim(); a.answer = an.value.trim(); view();
        });
      }));
      row.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '算了', on: { click: view } }));
      q.focus();
    }
    view();
    return row;
  }

  /* ---------- 没答上来的问题（第 4.1 节） ---------- */

  function gapsSection(list, err) {
    var sec = section('', '大家问了、资料里却答不上来的问题。写个答案存成标准答案，下次就能答上；不相干的点"不用管"。');
    var title = h('h2', { class: 'panel-title' }, '没答上来的问题', h('span', { class: 'count-pill', 'aria-label': '还有几条' }));
    sec.replaceChild(title, sec.querySelector('.panel-title'));
    var rows = (list || []).slice();
    var acts = h('div', { class: 'panel-acts' });
    var head = h('div', { class: 'panel-head' });
    sec.insertBefore(head, title);
    head.appendChild(title);
    head.appendChild(acts);
    var box = h('div', { class: 'gap-list' });
    sec.appendChild(box);
    function reload() {
      return api('GET', apiUrl('/api/kb/gaps', { status: 'open' })).then(function (d) { rows = normGaps(d); draw(); });
    }
    function drawActs() {
      clear(acts);
      acts.appendChild(h('a', { class: 'btn btn-ghost btn-sm', href: apiUrl('/api/kb/gaps/export', { t: S.token }), download: '没答上来的问题.csv',
        title: '下载成表格（Excel 能直接打开）', text: '导出' }));
      if (S.shared && S.shared.configured && !S.shared.missing) {
        acts.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '交给管资料的人',
          title: '把还开着的这些问题写到公司共享目录里，管资料的人能看到', on: { click: function (e) {
            var b = e.currentTarget; b.disabled = true;
            return api('POST', '/api/kb/gaps/submit', {}).then(function (r) {
              b.disabled = false;
              toast('交上去了' + (r && r.count != null ? '：' + r.count + ' 个问题' : '') + '。管资料的人会在共享目录里看到' + (r && r.path ? '（' + r.path + '）' : '') + '。', 'info');
            }, function (ex) { b.disabled = false; throw ex; });
          } } }));
      }
    }
    function draw() {
      var pill = title.querySelector('.count-pill');
      pill.textContent = rows.length ? String(rows.length) : '';
      pill.hidden = !rows.length;
      drawActs();
      clear(box);
      if (err && !rows.length) { box.appendChild(h('p', { class: 'form-error', text: (err && err.message) || '没有读到。' })); return; }
      if (!rows.length) { box.appendChild(emptyRow('现在没有。Hspace 答不上来、或者回答被点了"不对"的问题会记在这里。')); return; }
      rows.forEach(function (g) { box.appendChild(gapRow(g, function () { rows = rows.filter(function (x) { return x.id !== g.id; }); draw(); })); });
    }
    draw();
    sec._reload = reload;
    return sec;
  }

  function gapRow(g, gone) {
    var row = h('div', { class: 'gap' });
    function view() {
      clear(row);
      append(row, [
        h('div', { class: 'gap-q', text: g.question }),
        h('div', { class: 'gap-meta' },
          h('span', { class: 'kb-badge' + (g.reason === 'down' ? ' tone-warn' : ''), text: gapReasonText(g.reason) || '没答上来' }),
          h('span', { class: 'num', text: '问了 ' + groupNum(g.count) + ' 次' }),
          g.last_ts ? h('span', { title: g.first_ts ? '第一次 ' + formatTime(g.first_ts) : null, text: '最近 ' + relativeTime(g.last_ts) }) : null,
          g.note ? h('span', { class: 'gap-note', text: '备注：' + g.note }) : null),
        h('div', { class: 'gap-acts' },
          h('button', { class: 'btn btn-sm', type: 'button', text: '写答案', on: { click: write } }),
          h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '不用管', title: '不是资料该管的问题，不再列出',
            on: { click: function (e) {
              e.currentTarget.disabled = true;
              return api('PATCH', '/api/kb/gaps/' + encodeURIComponent(g.id), { status: 'ignored' }).then(function () {
                gone(); toast('不再列出这个问题。', 'info');
              }, function (ex) { view(); throw ex; });
            } } }),
          g.session_id ? h('a', { class: 'btn btn-ghost btn-sm', href: '#/task/' + encodeURIComponent(g.session_id), text: '去那次对话' }) : null)]);
    }
    function write() {
      clear(row);
      row.appendChild(h('div', { class: 'gap-q', text: g.question }));
      var ta = h('textarea', { rows: 3, placeholder: '例如：一线城市每晚不超过 800 元（《差旅管理办法（2026 版）》4.2）。', 'aria-label': '这个问题的答案' });
      var form = inlineForm([field('答案', ta, '存成标准答案后，下次有人这么问，Hspace 按它回答。')], '存成标准答案', function () {
        var t = ta.value.trim();
        if (!t) throw new Error('先写一下答案。');
        return api('POST', '/api/kb/gaps/' + encodeURIComponent(g.id) + '/answer', { answer: t }).then(function () {
          gone(); toast('存成标准答案了。', 'info');
          var ans = document.querySelector('.ans-list');
          if (ans && ans._reload) ans._reload();
        });
      });
      form.querySelector('.form-actions').appendChild(h('button', { class: 'btn btn-ghost', type: 'button', text: '算了', on: { click: view } }));
      form.addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.preventDefault(); view(); } });
      row.appendChild(form);
      ta.focus();
    }
    view();
    return row;
  }

  /* ---------- 检索评测（第 4.3 节）：默认收起 ---------- */

  function evalSection(data, err) {
    var det = h('details', { class: 'panel eval' }, h('summary', { class: 'panel-title eval-sum' }, '检索评测',
      h('span', { class: 'eval-sum-sub', text: data.items.length ? data.items.length + ' 道题' + (data.runs[0] ? ' · 上次前 3 条命中 ' + evalPct(data.runs[0], 3) + '%' : '') : '' })));
    det.appendChild(h('p', { class: 'panel-desc', text: '一组"问题 → 应该找到的文件"。改了资料、换了向量模型之后跑一遍，看检索变好了还是变坏了。只测检索，不用模型。' }));
    var st = { items: data.items, runs: data.runs, last: null };
    var tableBox = h('div', { class: 'eval-items' });
    var resBox = h('div', { class: 'eval-res', 'aria-live': 'polite' });
    var kwOnly = h('input', { type: 'checkbox' });
    function reload() {
      return api('GET', '/api/kb/eval').then(function (d) { var n = normEval(d); st.items = n.items; st.runs = n.runs; drawItems(); });
    }
    function drawItems() {
      clear(tableBox);
      if (err && !st.items.length) { tableBox.appendChild(h('p', { class: 'form-error', text: (err && err.message) || '没有读到评测题。' })); return; }
      if (!st.items.length) { tableBox.appendChild(emptyRow('还没有题。点"加一题"，或者"从点过有用的回答里生成"。')); return; }
      var tb = h('tbody');
      st.items.forEach(function (it) {
        tb.appendChild(h('tr', {},
          h('td', { text: it.question }),
          h('td', { class: 'small' }, it.expect.map(function (x) { return h('span', { class: 'tag', text: x }); })),
          h('td', { class: 'act' }, h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '删', 'aria-label': '删掉这道题：' + clip(it.question, 30),
            on: { click: function () {
              return api('DELETE', '/api/kb/eval/' + encodeURIComponent(it.id)).then(function () {
                st.items = st.items.filter(function (x) { return x.id !== it.id; }); drawItems();
              });
            } } }))));
      });
      tableBox.appendChild(h('div', { class: 'table-wrap' }, h('table', { class: 'table eval-table' },
        h('thead', {}, h('tr', {}, h('th', { text: '问题' }), h('th', { text: '应该找到的文件' }), h('th', { class: 'act', text: '' }))), tb)));
    }
    function drawResult(run) {
      clear(resBox);
      if (!run) return;
      var prev = st.runs.filter(function (r) { return r.id !== run.id; })[0] || null;
      var cmp = evalCompare(run, prev);
      resBox.appendChild(h('div', { class: 'eval-score' }, cmp.map(function (c) {
        return h('div', { class: 'eval-cell' + (c.delta > 0 ? ' is-up' : c.delta < 0 ? ' is-down' : '') },
          h('span', { class: 'eval-k', text: '前 ' + c.k + ' 条命中' }),
          h('span', { class: 'eval-pct num', text: c.pct + '%' }),
          h('span', { class: 'eval-delta', text: deltaText(c.delta) || ' ' }));
      })));
      resBox.appendChild(h('p', { class: 'small muted', text: run.total + ' 道题 · ' + evalModeText(run.mode) + (run.ms != null ? ' · ' + groupNum(run.ms) + ' 毫秒' : '') +
        (run.ts ? ' · ' + formatTime(run.ts) : '') }));
      if (run.misses.length) {
        var ul = h('ul', { class: 'eval-miss' });
        run.misses.forEach(function (m) {
          ul.appendChild(h('li', {},
            h('div', { class: 'eval-mq', text: m.question }),
            h('div', { class: 'eval-mrow' }, h('span', { class: 'eval-ml', text: '应该是' }), h('span', { text: m.expect.join('、') || '—' })),
            h('div', { class: 'eval-mrow' }, h('span', { class: 'eval-ml', text: '实际是' }), h('span', { class: 'muted', text: m.got.length ? m.got.slice(0, 5).join('、') : '什么都没找到' }))));
        });
        resBox.appendChild(h('div', { class: 'kv-caption', text: '前 5 条里没找到应该找到的文件（' + run.misses.length + ' 题）' }));
        resBox.appendChild(ul);
      } else if (run.total && run.hasMisses) resBox.appendChild(h('p', { class: 'small', text: '每道题前 5 条里都找到了应该找到的文件。' }));
    }
    // 加一题
    var q = h('input', { type: 'text', placeholder: '例如：总监去上海住宿一晚最多多少？' });
    var ex = h('input', { type: 'text', placeholder: '例如：差旅管理办法（2026 版）' });
    var addForm = inlineForm([field('问题', q), field('应该找到的文件', ex, '写文件名就行，不用写扩展名。几份就用分号隔开。')], '加上', function () {
      var exp = parseExpect(ex.value);
      if (!q.value.trim() || !exp.length) throw new Error('问题和应该找到的文件都要写。');
      return api('POST', '/api/kb/eval', { question: q.value.trim(), expect: exp }).then(function () {
        q.value = ''; ex.value = ''; addForm.hidden = true; addBtn.hidden = false; addBtn.focus();
        return reload();
      });
    });
    addForm.hidden = true;
    addForm.addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.preventDefault(); addForm.hidden = true; addBtn.hidden = false; addBtn.focus(); } });
    var addBtn = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '加一题', on: { click: function () { addForm.hidden = false; addBtn.hidden = true; q.focus(); } } });
    var file = h('input', { type: 'file', accept: '.csv,.xlsx,text/csv', hidden: true });
    file.addEventListener('change', guard(function () {
      var f = file.files && file.files[0];
      file.value = '';
      if (!f) return;
      return fetch(apiUrl('/api/kb/eval/import', { name: f.name }), { method: 'POST', cache: 'no-store', body: f,
        headers: { 'X-Token': S.token, 'Content-Type': 'application/octet-stream' } }).then(function (r) {
        return r.text().then(function (txt) {
          var d = null; try { d = txt ? JSON.parse(txt) : null; } catch (e) { d = null; }
          if (!r.ok) throw new Error(apiErrorMessage(r.status, d));
          return d || {};
        });
      }, function () { throw new Error('连不上 Agent 程序，表格没有传上去。'); }).then(function (d) {
        // 真后端：{added, skipped: 数字, reasons: [{row, why}]}；row 是表里的行号（含表头）
        var skipped = Array.isArray(d.reasons) ? d.reasons : Array.isArray(d.skipped) ? d.skipped : [];
        var nSkip = typeof d.skipped === 'number' ? d.skipped : skipped.length;
        var why = skipped.slice(0, 3).map(function (x) {
          return x && typeof x === 'object' ? (x.row ? '第 ' + x.row + ' 行' + (x.why || x.reason ? '：' : '') : '') + str(x.why || x.reason) : str(x);
        }).filter(Boolean);
        toast('导入了 ' + (d.added != null ? d.added : d.imported != null ? d.imported : 0) + ' 道题' + (nSkip ? '，跳过 ' + nSkip + ' 道' + (why.length ? '：' + why.join('；') : '') : '') + '。', 'info');
        return reload();
      });
    }));
    var actions = h('div', { class: 'form-actions eval-acts' },
      addBtn,
      h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '导入…', title: '选一个表格：两列"问题""应命中的文件"，一格里几个文件用分号隔开',
        on: { click: function () { file.click(); } } }),
      h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '从点过有用的回答里生成', on: { click: function (e) {
        var b = e.currentTarget; b.disabled = true;
        return api('POST', '/api/kb/eval/seed', {}).then(function (d) {
          b.disabled = false;
          var n = d && (d.added != null ? d.added : d.count);
          toast(n ? '加了 ' + n + ' 道题。' : '没有能加的：还没有点过"有用"、并且引用了资料的回答，或者已经都加过了。', 'info');
          return reload();
        }, function (ex2) { b.disabled = false; throw ex2; });
      } } }),
      h('span', { class: 'eval-run' },
        h('label', { class: 'check check-inline' }, kwOnly, h('span', { text: '只用关键词' })),
        h('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '跑一遍', on: { click: function (e) {
          if (!st.items.length) { toast('还没有题。先加几道。', 'info'); return; }
          var b = e.currentTarget; b.disabled = true; b.textContent = '正在跑…';
          clear(resBox);
          resBox.dataset.fresh = '1';
          return api('POST', '/api/kb/eval/run', { mode: kwOnly.checked ? 'keyword' : 'auto' }).then(function (d) {
            b.disabled = false; b.textContent = '跑一遍';
            var run = normEvalRun(d);
            drawResult(run);
            if (run) st.runs = [run].concat(st.runs.filter(function (r) { return r.id !== run.id; }));
          }, function (ex3) { b.disabled = false; b.textContent = '跑一遍'; throw ex3; });
        } } })));
    det.appendChild(tableBox);
    det.appendChild(actions);
    det.appendChild(file);
    det.appendChild(addForm);
    det.appendChild(resBox);
    drawItems();
    // 打开时显示上一次的结果；有逐题明细的接口（GET /api/kb/eval/runs/<id>）就补上没命中的题
    if (st.runs[0]) {
      drawResult(st.runs[0]);
      var last = st.runs[0];
      api('GET', '/api/kb/eval/runs/' + encodeURIComponent(last.id)).then(function (d) {
        var r = normEvalRun(d);
        if (!r || resBox.dataset.fresh) return;
        if (!r.hasMisses && d && d.detail && Array.isArray(d.detail.items)) {
          r.misses = d.detail.items.filter(function (x) { return x && !(x.rank > 0 && x.rank <= 5); }).map(function (x) {
            return { question: str(x.question), expect: strList(x.expect), got: strList(x.got) };
          });
          r.hasMisses = true;
        }
        if (r.hasMisses) { st.runs[0] = r; drawResult(r); }
      }, function () { /* 没有这个接口：只有分数 */ });
    }
    return det;
  }

  /* ---------- 一个资料库的详情 ---------- */

  var DOC_FILTERS = [['', '全部'], ['ok', '已收录'], ['failed', '没收进去'], ['skipped', '跳过了']];

  function pageLibrary(body, alive, libId) {
    var ui = { q: '', status: '', tag: '', open: {} };
    var docs = [], lib = null, lastDone = -1;
    function fetchDocs() {
      return api('GET', '/api/libraries/' + encodeURIComponent(libId) + '/docs').then(function (d) {
        docs = asList(d, 'docs').map(normDoc).filter(Boolean);
        docs.forEach(function (x) { if (x.id) S.docNames[x.id] = x.title || fileName(x.path); });
        DOCS_CACHE.byLib[libId] = { at: Date.now(), docs: docs };
      });
    }
    return Promise.all([loadLibrariesFresh(), fetchDocs(), loadShared()]).then(function () {
      if (!alive()) return;
      lib = (S.libs || []).filter(function (l) { return l.id === libId; })[0];
      clear(body);
      if (!lib) {
        body.appendChild(emptyRow('没有这个资料库，可能已经删掉了。'));
        body.appendChild(h('a', { class: 'btn', href: buildHash(S.mode, 'kb'), text: '回到知识库' }));
        return;
      }
      setText($('page-title'), lib.name);
      var sub = $('page-sub');
      setText(sub, lib.note || '');
      show(sub, !!lib.note);
      var ph = $('page-title');
      if (ph && ph.parentNode) ph.parentNode.insertBefore(h('nav', { class: 'crumb', 'aria-label': '位置' },
        h('a', { href: buildHash(S.mode, 'kb'), text: '知识库' }), h('span', { 'aria-hidden': 'true', text: ' / ' })), ph);

      // 状态和两个动作
      var stBox = h('div', { class: 'lib-status' });
      function drawStatus() {
        clear(stBox);
        var cur = (S.libs || []).filter(function (l) { return l.id === libId; })[0] || lib;
        lib = cur;
        var sl = sharedLibOf(cur);
        var cs = cardStatsText(cur.cards);
        append(stBox, [
          h('div', { class: 'lib-status-line' },
            !cur.enabled ? h('span', { class: 'lib-state tone-empty' }, h('span', { class: 'lib-dot', 'aria-hidden': 'true' }), '已停用') : libStatePill(cur),
            cur.shared ? h('span', { class: 'kb-badge tone-co', text: '公司' }) : null,
            cur.shared && (sl || cur.version) ? h('span', { class: 'lib-ver', text: sl ? sharedLibText(sl) : '第 ' + cur.version + ' 版' }) : null,
            h('span', { class: 'lib-count', text: groupNum(cur.docs) + ' 份资料 · ' + groupNum(cur.parts) + ' 段' + (cur.vectors ? ' · ' + groupNum(cur.vectors) + ' 段已算向量' : '') }),
            cs ? h('span', { class: 'lib-cards' + (cardsBusy(cur.cards) ? ' is-busy' : ''), title: '每份文件一张卡片：目录、摘要、标签。Hspace 问"这份文件讲什么"时用它', text: cs }) : null,
            langText(cur.lang) ? h('span', { class: 'lib-lang', text: langText(cur.lang) }) : null,
            syncedText(cur) ? h('span', { class: 'lib-synced', text: syncedText(cur) }) : null),
          progressBar(cur),
          cur.state === 'indexing' && cur.progress.current ? h('p', { class: 'lib-current mono', text: '正在读：' + cur.progress.current }) : null,
          cardsReason(cur.cards) && !cur.shared ? h('p', { class: 'small muted lib-cards-why', text: cardsReason(cur.cards) }) : null,
          sl && sl.error ? h('p', { class: 'small lib-shared-err', text: sl.error }) : null,
          sl && sl.vectors_why ? h('p', { class: 'small muted', text: '语义检索：' + sl.vectors_why }) : null,
          cur.tags.length ? tagFilterRow(cur.tags) : null,
          cur.lang === 'en' ? h('p', { class: 'small muted lib-lang-hint', text: '这个资料库以英文为主。用中文问时，Hspace 会提醒自己也用英文的说法查。' }) : null]);
      }
      function tagFilterRow(tags) {
        return h('div', { class: 'tag-filter', role: 'group', 'aria-label': '按标签筛文档' },
          h('span', { class: 'tag-filter-label', text: '标签' }),
          tags.map(function (t) {
            var on = ui.tag === t.tag;
            return h('button', { class: 'chip' + (on ? ' is-on' : ''), type: 'button', 'aria-pressed': on ? 'true' : 'false',
              title: on ? '再点一下不筛了' : '只看带这个标签的文档', on: { click: function () { ui.tag = on ? '' : t.tag; drawStatus(); drawDocs(); } } },
              t.tag, t.docs ? h('span', { class: 'chip-n', text: String(t.docs) }) : null);
          }));
      }
      drawStatus();
      var actions = lib.shared ? sharedLibActions(lib, function () { return loadLibrariesFresh().then(drawStatus); })
        : h('div', { class: 'form-actions lib-actions' },
        h('button', { class: 'btn', type: 'button', text: '重新收录', title: '把来源文件夹从头扫一遍：改过的重读，删掉的去掉', on: { click: function () {
          return api('POST', '/api/libraries/' + encodeURIComponent(libId) + '/reindex').then(function () {
            toast('开始重新收录「' + lib.name + '」。', 'info');
            return loadLibrariesFresh().then(drawStatus);
          });
        } } }),
        h('button', { class: 'btn btn-ghost btn-danger-text', type: 'button', text: '删除这个资料库',
          on: { click: confirmThen('删除资料库「' + lib.name + '」？\n只删索引，不动文件：文件夹里的文件都还在。', function () {
            return api('DELETE', '/api/libraries/' + encodeURIComponent(libId)).then(function () {
              S.scope = S.scope.filter(function (x) { return x !== libId; });
              toast('资料库已删除。文件夹里的文件没有动。', 'info');
              go('#/kb');
            });
          }) } }),
        exportButton(lib));
      var exportOut = h('div', { class: 'lib-export-out', 'aria-live': 'polite' });
      var top = h('section', { class: 'panel lib-top' }, stBox, actions, exportOut);
      body.appendChild(top);

      // 来源文件夹（公司共享的库没有：它由公司统一建好，在这台电脑上只读）
      var srcSec = section('来源', lib.shared ? '这是公司统一建好的资料库，从共享目录同步过来。这里不能加来源、不能重新收录，可以停用。'
        : '这个资料库收哪些文件夹或文件。程序只读，不改也不删。');
      var srcList = h('ul', { class: 'lib-sources' });
      lib.sources.forEach(function (s) {
        srcList.appendChild(h('li', {}, icon(IC_FOLDER, 14), h('span', { class: 'mono', text: s.path }),
          h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '去掉',
            on: { click: confirmThen('不再收录「' + s.path + '」？它的资料会从这个库里去掉，文件不动。', function () {
              return api('DELETE', '/api/libraries/' + encodeURIComponent(libId) + '/sources/' + encodeURIComponent(s.id)).then(function () { return renderPage('kb', libId); });
            }) } })));
      });
      if (!lib.sources.length && !lib.shared) srcList.appendChild(h('li', { class: 'muted', text: '还没有来源。' }));
      if (lib.shared) clear(srcList);
      srcSec.appendChild(srcList);
      var manual = h('input', { type: 'text', class: 'mono', placeholder: '文件夹或文件的路径' });
      var manualForm = inlineForm([field('路径', manual)], '加上', function () {
        var p = manual.value.trim();
        if (!p) throw new Error('请填写路径。');
        return addSource(p);
      });
      manualForm.hidden = !S.noPicker;
      function addSource(p) {
        return api('POST', '/api/libraries/' + encodeURIComponent(libId) + '/sources', { path: p }).then(function () {
          toast('加上了，正在收录。', 'info');
          return renderPage('kb', libId);
        });
      }
      srcSec.appendChild(h('div', { class: 'form-actions', hidden: lib.shared }, h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '添加文件夹…',
        hidden: S.noPicker, on: { click: function () {
          if (S.picking) return;
          S.picking = true;
          var note = pickNote('请在弹出的窗口里选择文件夹…');
          return api('POST', '/api/pick_folder', {}).then(function (d) {
            S.picking = false; note();
            if (!d || d.supported === false) { S.noPicker = true; manualForm.hidden = false; manual.focus(); return; }
            if (d.path) return addSource(str(d.path));
          }, function (e) { S.picking = false; note(); if (e && (e.missing || e.status === 404)) { S.noPicker = true; manualForm.hidden = false; return; } throw e; });
        } } })));
      if (lib.shared) manualForm.hidden = true;
      srcSec.appendChild(manualForm);
      body.appendChild(srcSec);

      // 文档表
      var docSec = section('文档', '');
      var q = h('input', { type: 'search', placeholder: docs.some(function (x) { return x.hasCard; }) ? '按名字或摘要筛' : '按名字筛', 'aria-label': '按名字筛文档' });
      var sel = h('select', { 'aria-label': '按状态筛' });
      DOC_FILTERS.forEach(function (f) { sel.appendChild(h('option', { value: f[0], text: f[1] })); });
      var count = h('span', { class: 'doc-count muted small', 'aria-live': 'polite' });
      var tableBox = h('div', { class: 'table-wrap' });
      q.addEventListener('input', function () { ui.q = q.value; drawDocs(); });
      sel.addEventListener('change', function () { ui.status = sel.value; drawDocs(); });
      docSec.appendChild(h('div', { class: 'doc-filter' }, q, sel, count));
      docSec.appendChild(tableBox);
      body.appendChild(docSec);

      function drawDocs() {
        var shown = filterDocs(docs, ui.q, ui.status, ui.tag);
        var failed = docs.filter(function (d) { return d && d.status === 'failed'; }).length;
        count.textContent = shown.length === docs.length ? '共 ' + docs.length + ' 份' + (failed ? '，' + failed + ' 份没收进去' : '')
          : '显示 ' + shown.length + ' / ' + docs.length + ' 份' + (ui.tag ? '（标签：' + ui.tag + '）' : '');
        clear(tableBox);
        if (!docs.length) { tableBox.appendChild(emptyRow(lib.state === 'indexing' ? '正在收录，文档会陆续出现。' : '这个资料库里还没有文档。')); return; }
        if (!shown.length) { tableBox.appendChild(emptyRow('没有符合条件的文档。')); return; }
        // 有文档卡片的新后端：点名字打开卡片，片段数那一格点了看切片；老后端照旧点名字看切片
        var cards = docs.some(function (x) { return x.hasCard; });
        var hasVer = docs.some(function (x) { return x.version_label; });
        var ncol = 4 + (hasVer ? 1 : 0);
        var tbl = h('table', { class: 'table doc-table' + (cards ? ' has-cards' : '') }, h('thead', {}, h('tr', {},
          h('th', { text: '文档' }), h('th', { text: '类型' }), hasVer ? h('th', { text: '版本' }) : null,
          h('th', { class: 'num', text: '片段' }), h('th', { text: '状态' }))));
        var tb = h('tbody');
        shown.slice(0, 500).forEach(function (d) {
          var id = str(d.id), open = !!ui.open[id], st = d.status || 'ok';
          var sumLine = summaryLine(d);
          var toggleParts = function () { ui.open[id] = !ui.open[id]; drawDocs(); };
          tb.appendChild(h('tr', { class: 'doc-row st-' + st + (open ? ' is-open' : '') },
            h('td', { class: 'doc-cell' },
              cards && st === 'ok'
                ? h('button', { class: 'doc-open', type: 'button', 'aria-haspopup': 'dialog', title: '打开文档卡片：摘要、目录、标签',
                    on: { click: function (e) { openDocCard(id, e.currentTarget, function (card) {
                      // 卡片里改了摘要或标签：表格里跟着变
                      d.summary = card.summary; d.summary_by = card.summary_by; d.tags = card.tags; d.card_state = card.card_state; drawDocs();
                    }); } } },
                    h('span', { class: 'doc-title', text: d.title || fileName(d.path) }))
                : h('button', { class: 'doc-open', type: 'button', 'aria-expanded': open ? 'true' : 'false', disabled: !d.parts,
                    title: d.parts ? '看它被切成了哪些片段' : null, on: { click: toggleParts } },
                    h('span', { class: 'doc-title', text: d.title || fileName(d.path) })),
              d.tags.length ? h('span', { class: 'doc-tags' }, d.tags.map(function (t) { return h('span', { class: 'tag', text: t }); })) : null,
              sumLine ? h('div', { class: 'doc-sum' }, d.summary_by === 'extract' ? h('span', { class: 'kb-badge', text: '开头摘录' }) : null, h('span', { text: sumLine }))
                : cards && st === 'ok' && d.card_state !== 'ready' ? h('div', { class: 'doc-sum is-wait', text: d.card_state === 'failed' ? '摘要没写成' : '摘要还在写' }) : null,
              h('div', { class: 'mono small muted doc-path', text: d.path }),
              d.warning ? h('div', { class: 'small tone-warn', text: str(d.warning) }) : null,
              st === 'failed' && d.error ? h('div', { class: 'doc-error', text: str(d.error) }) : null,
              st === 'skipped' && d.error ? h('div', { class: 'small muted', text: str(d.error) }) : null),
            h('td', { class: 'small', text: docKindText(d.kind) }),
            hasVer ? h('td', { class: 'small', text: d.version_label }) : null,
            h('td', { class: 'num mono' }, cards && d.parts
              ? h('button', { class: 'linklike num', type: 'button', 'aria-expanded': open ? 'true' : 'false', title: '看它被切成了哪些片段',
                  text: groupNum(d.parts), on: { click: toggleParts } })
              : (d.parts != null ? groupNum(d.parts) : '')),
            h('td', {}, h('span', { class: 'doc-st tone-' + (st === 'ok' ? 'ok' : st === 'failed' ? 'warn' : 'empty') },
              h('span', { class: 'lib-dot', 'aria-hidden': 'true' }), docStatusText(st)))));
          if (open) {
            var cell = h('td', { colspan: String(ncol) }, h('p', { class: 'muted small', text: '正在读取…' }));
            tb.appendChild(h('tr', { class: 'parts-row' }, cell));
            loadParts(id, cell);
          }
        });
        tbl.appendChild(tb);
        tableBox.appendChild(tbl);
        if (shown.length > 500) tableBox.appendChild(h('p', { class: 'muted small', text: '只列了前 500 份，用上面的筛选找。' }));
      }
      drawDocs();

      var cardsAt = 0, cardsTimer = null;
      S.kbLive = function (p) {
        if (!alive() || str(p.library_id) !== libId) return;
        drawStatus();
        if (p.__cards) {
          // 后台每写完一份摘要推一次：最多 3 秒重取一次文档表
          if (cardsTimer) return;
          cardsTimer = setTimeout(function () {
            cardsTimer = null; cardsAt = Date.now();
            fetchDocs().then(function () { if (alive()) drawDocs(); }, function () {});
          }, Math.max(0, 3000 - (Date.now() - cardsAt)));
          return;
        }
        if (p.done !== lastDone) { lastDone = p.done; fetchDocs().then(function () { if (alive()) drawDocs(); }, function () {}); }
      };
      pollWhile(alive, function () { return lib && lib.state === 'indexing'; }, function () {
        return Promise.all([loadLibrariesFresh(), fetchDocs()]).then(function () { if (alive()) { drawStatus(); drawDocs(); } });
      });
    });
  }

  /** 公司共享的库：只有"停用 / 启用"。 */
  function sharedLibActions(lib, after) {
    var sl = sharedLibOf(lib);
    // 共享目录里已经没有这个库了（或者不用共享目录了）：本机留着的这份可以删
    var orphan = (sl && sl.state === 'error' && /已经没有/.test(sl.error)) || (S.shared && !S.shared.missing && !S.shared.configured);
    return h('div', { class: 'form-actions lib-actions' },
      orphan ? h('button', { class: 'btn btn-ghost btn-danger-text', type: 'button', text: '删掉本机这份',
        on: { click: confirmThen('删掉本机留着的「' + lib.name + '」？公司已经不再提供它了。只删这台电脑上的索引。', function () {
          return api('DELETE', '/api/libraries/' + encodeURIComponent(lib.id)).then(function () { toast('删掉了。', 'info'); go('#/kb'); });
        }) } }) : null,
      h('button', { class: 'btn', type: 'button', text: lib.enabled ? '停用' : '启用',
        title: lib.enabled ? '这台电脑上先不查这个库（不删，随时能再启用）' : '重新开始查这个库',
        on: { click: function (e) {
          var b = e.currentTarget; b.disabled = true;
          var next = !lib.enabled;
          return api('PATCH', '/api/libraries/' + encodeURIComponent(lib.id), { enabled: next }).then(function () {
            lib.enabled = next;
            toast(next ? '「' + lib.name + '」启用了。' : '「' + lib.name + '」停用了。Hspace 先不查它。', 'info');
            return renderPage('kb', lib.id);
          }, function (ex) { b.disabled = false; throw ex; });
        } } }));
  }

  /** 自己建的库："导出给大家用"（写到公司共享目录）。共享目录这个功能没有时（老后端）不显示。 */
  function exportButton(lib) {
    if (!S.shared || S.shared.missing) return null;
    return h('button', { class: 'btn btn-ghost', type: 'button', text: '导出给大家用',
      title: S.shared.configured ? '把这个库的索引写到公司共享目录，别的电脑同步后就能直接用' : '先在 设置 → 公司共享目录 里填好共享目录',
      on: { click: function (e) {
        var b = e.currentTarget, out = b.closest('.lib-top') && b.closest('.lib-top').querySelector('.lib-export-out');
        if (!S.shared.configured) {
          toast('还没有设置公司共享目录。先到 设置 → 公司共享目录 填好路径。', 'info', { label: '去设置', run: function () { go('#/settings/shared'); } });
          return;
        }
        b.disabled = true;
        b.textContent = '正在导出…';
        return api('POST', '/api/libraries/' + encodeURIComponent(lib.id) + '/export', {}).then(function (d) {
          b.disabled = false; b.textContent = '导出给大家用';
          d = d || {};
          var where = str(d.dir || d.path), ver = nonNeg(d.version || (d.manifest && d.manifest.version));
          if (out) {
            clear(out);
            out.appendChild(h('p', { class: 'lib-export-ok' }, h('span', { text: '导出好了' + (ver ? '：第 ' + ver + ' 版' : '') + '。' }),
              where ? h('span', { class: 'mono', text: where }) : null,
              h('span', { class: 'muted', text: '别的电脑下次同步时会拿到。' })));
          }
          loadShared(true);
        }, function (ex) { b.disabled = false; b.textContent = '导出给大家用'; throw ex; });
      } } });
  }

  /* ---------- 文档卡片（第 1 节）：右侧抽屉 ---------- */

  var DOCS_CACHE = { byLib: {}, tried: {} };   // 资料库编号 → {at, docs}，"#"选文件和"指定文件…"用
  var CARD = { el: null, back: null, docId: '', onChange: null, my: 0 };

  function cardDrawer() {
    var el = $('doc-card');
    if (!el || CARD.bound) return el;
    CARD.bound = true;
    el.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !e.isComposing) { e.preventDefault(); e.stopPropagation(); closeDocCard(); return; }
      trapTab(e, el);
    });
    var sc = $('card-scrim');
    if (sc) sc.addEventListener('click', function () { closeDocCard(); });
    return el;
  }

  function closeDocCard() {
    var el = $('doc-card');
    if (!el || el.hidden) return false;
    el.hidden = true;
    clear(el);
    CARD.docId = '';
    var sc = $('card-scrim');
    if (sc) sc.hidden = true;
    var b = CARD.back;
    CARD.back = null;
    if (b && document.contains(b)) { try { b.focus(); } catch (e) { /* 忽略 */ } }
    return true;
  }

  function openDocCard(docId, backTo, onChange) {
    var el = cardDrawer(), sc = $('card-scrim');
    if (!el) return;
    CARD.back = backTo || document.activeElement;
    CARD.docId = docId;
    CARD.onChange = onChange || null;
    var my = ++CARD.my;
    clear(el);
    el.appendChild(cardHead('文档卡片', null));
    el.appendChild(h('p', { class: 'muted small dc-pad', text: '正在读取…' }));
    el.hidden = false;
    if (sc) sc.hidden = false;
    var x = el.querySelector('.dc-close');
    if (x) x.focus();
    return api('GET', '/api/kb/docs/' + encodeURIComponent(docId) + '/card').then(function (d) {
      if (my !== CARD.my || el.hidden) return;
      var c = normCard(d);
      if (!c) throw new Error('没有读到这份文档的卡片。');
      drawCard(el, c);
    }, function (e) {
      if (my !== CARD.my || el.hidden) return;
      clear(el);
      el.appendChild(cardHead('文档卡片', null));
      el.appendChild(h('p', { class: 'form-error dc-pad', text: e && (e.status === 404 || e.status === 405) && /接口/.test(e.message || '')
        ? '程序还没有文档卡片功能。更新后再来。' : (e && e.message) || '没有读到这份文档的卡片。' }));
      var cl = el.querySelector('.dc-close'); if (cl) cl.focus();
    });
  }

  function cardHead(title, c) {
    return h('div', { class: 'dc-head' },
      h('div', { class: 'dc-titles' },
        h('h2', { class: 'dc-title', text: title }),
        c ? h('div', { class: 'dc-sub' }, [c.doc.library, docKindText(c.doc.kind), c.doc.version_label, langText(c.lang)].filter(Boolean).join(' · ')) : null),
      h('button', { class: 'toast-x dc-close', type: 'button', 'aria-label': '关闭文档卡片', title: '关闭（Esc）', text: '×', on: { click: function () { closeDocCard(); } } }));
  }

  function drawCard(el, c) {
    clear(el);
    // 公司共享的库：摘要和标签随公司的包来，这台电脑上不能改（后端会 400），入口都收起来
    var ro = (S.libs || []).some(function (l) { return l.id === c.doc.library_id && l.shared; });
    var changed = function (nc) { if (CARD.onChange) { try { CARD.onChange(nc); } catch (e) { /* 忽略 */ } } };
    function patch(body) {
      return api('PATCH', '/api/kb/docs/' + encodeURIComponent(c.doc.id), body).then(function (d) {
        var nc = normCard(d) || Object.assign({}, c, body, body.summary != null ? { summary_by: 'user' } : {});
        if (!nc.doc.id) nc.doc = c.doc;
        changed(nc);
        return nc;
      });
    }
    el.appendChild(cardHead(c.doc.title, c));
    var scroll = h('div', { class: 'dc-body' });
    el.appendChild(scroll);
    if (c.doc.path) scroll.appendChild(h('p', { class: 'mono small muted dc-path', text: c.doc.path }));
    if (ro) scroll.appendChild(h('p', { class: 'locked-note dc-ro', role: 'note' }, icon('lock', 13),
      h('span', { text: '公司共享的资料库：摘要和标签跟着公司的版本走，这里不能改。' })));
    scroll.appendChild(h('div', { class: 'dc-acts' },
      h('a', { class: 'btn btn-sm', href: kbFileUrl(c.doc.id), target: '_blank', rel: 'noopener', text: '打开原文件' }),
      ro ? null : h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '重新写摘要',
        title: c.summary_by === 'user' ? '你改过这份摘要。重新写会让模型按原文重写一份' : '让模型按原文重写一份摘要（在后台写，写好后这里会变）',
        on: { click: function (e) {
          if (c.summary_by === 'user' && !window.confirm('这份摘要你改过。重新写会换成模型写的，确定吗？')) return;
          var b = e.currentTarget; b.disabled = true;
          return api('POST', '/api/kb/docs/' + encodeURIComponent(c.doc.id) + '/card', { action: 'regenerate' }).then(function () {
            b.textContent = '已排进去了';
            toast('排进去了。后台写好后，再打开这张卡片就能看到。', 'info');
          }, function (ex) { b.disabled = false; throw ex; });
        } } })));

    // 摘要（可以改）
    var sumSec = h('section', { class: 'dc-sec' });
    function drawSummary() {
      clear(sumSec);
      var by = summaryByText(c.summary_by);
      sumSec.appendChild(h('div', { class: 'dc-cap' }, h('span', { text: '摘要' }), by ? h('span', { class: 'kb-badge', text: by }) : null,
        ro ? null : h('button', { class: 'linklike dc-edit', type: 'button', text: c.summary ? '改' : '写一段', on: { click: editSummary } })));
      if (c.summary) sumSec.appendChild(h('p', { class: 'dc-summary', text: c.summary }));
      var note = cardStateText(c);
      if (note) sumSec.appendChild(h('p', { class: 'small muted', text: note }));
      if (c.summary_by === 'extract' && c.card_state === 'ready') sumSec.appendChild(h('p', { class: 'small muted', text: '这是文件开头的一段原文。接上模型后会换成模型写的摘要。' }));
    }
    function editSummary() {
      clear(sumSec);
      var ta = h('textarea', { rows: 5, maxlength: 200, value: c.summary, 'aria-label': '摘要' });
      var left = h('span', { class: 'small muted num' });
      function cnt() { left.textContent = ta.value.length + ' / 200'; }
      ta.addEventListener('input', cnt);
      cnt();
      var form = inlineForm([field('摘要', ta, '写这是什么文件、管什么事、适用于谁、最要紧的几条。你改过的不会被自动覆盖。')], '保存', function () {
        var t = ta.value.trim();
        if (!t) throw new Error('摘要不能空着。');
        return patch({ summary: t }).then(function (nc) { c = nc; drawSummary(); toast('摘要改好了。', 'info'); });
      });
      form.querySelector('.form-actions').appendChild(left);
      form.querySelector('.form-actions').insertBefore(h('button', { class: 'btn btn-ghost', type: 'button', text: '算了', on: { click: function () { drawSummary(); } } }),
        form.querySelector('.form-actions').lastChild);
      form.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !e.isComposing) { e.preventDefault(); e.stopPropagation(); drawSummary(); var b = sumSec.querySelector('.dc-edit'); if (b) b.focus(); } });
      sumSec.appendChild(form);
      ta.focus();
    }
    drawSummary();
    scroll.appendChild(sumSec);

    // 关键词
    if (c.keywords.length) {
      scroll.appendChild(h('section', { class: 'dc-sec' }, h('div', { class: 'dc-cap', text: '关键词' }),
        h('div', { class: 'dc-chips' }, c.keywords.map(function (k) { return h('span', { class: 'tag', text: k }); }))));
    }

    // 标签（可以加减）
    var tagSec = h('section', { class: 'dc-sec' });
    function drawTags(focusAdd) {
      clear(tagSec);
      tagSec.appendChild(h('div', { class: 'dc-cap' }, h('span', { text: '标签' }),
        ro ? null : h('span', { class: 'small muted', text: '用来筛文档、限定检索范围。最多 10 个。' })));
      var chips = h('div', { class: 'dc-chips' });
      if (ro) {
        c.tags.forEach(function (t) { chips.appendChild(h('span', { class: 'tag', text: t })); });
        if (!c.tags.length) chips.appendChild(h('span', { class: 'small muted', text: '没有标签' }));
        tagSec.appendChild(chips);
        return;
      }
      c.tags.forEach(function (t) {
        chips.appendChild(h('span', { class: 'tag tag-x' }, h('span', { text: t }),
          h('button', { class: 'tag-del', type: 'button', 'aria-label': '去掉标签「' + t + '」', title: '去掉', text: '×', on: { click: function () {
            return patch({ tags: removeTag(c.tags, t) }).then(function (nc) { c = nc; drawTags(true); });
          } } })));
      });
      var inp = h('input', { type: 'text', class: 'tag-input', maxlength: 20, placeholder: c.tags.length >= TAG_MAX ? '已经 10 个了' : '加一个标签，回车',
        'aria-label': '加一个标签', disabled: c.tags.length >= TAG_MAX });
      var err = h('span', { class: 'small form-error', role: 'alert', hidden: true });
      inp.addEventListener('keydown', guard(function (e) {
        if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
        e.preventDefault();
        var r = addTag(c.tags, inp.value);
        if (r.error) { err.textContent = r.error; err.hidden = false; return; }
        if (r.tags.length === c.tags.length) return;
        inp.disabled = true;
        return patch({ tags: r.tags }).then(function (nc) { c = nc; drawTags(true); }, function (ex) { inp.disabled = false; throw ex; });
      }));
      inp.addEventListener('input', function () { err.hidden = true; });
      chips.appendChild(inp);
      tagSec.appendChild(chips);
      tagSec.appendChild(err);
      if (focusAdd) setTimeout(function () { if (!inp.disabled) inp.focus(); }, 0);
    }
    drawTags(false);
    scroll.appendChild(tagSec);

    // 目录：点一项看那一节的原文
    var olSec = h('section', { class: 'dc-sec' }, h('div', { class: 'dc-cap' }, h('span', { text: '目录' }),
      c.outline.length ? h('span', { class: 'small muted', text: '点一项看那一节的原文' }) : null));
    if (!c.outline.length) olSec.appendChild(h('p', { class: 'small muted', text: c.card_state === 'outline' || c.card_state === 'ready' ? '这份文件没有标题，取不出目录。' : '目录还没取出来。' }));
    else {
      var ol = h('ul', { class: 'dc-outline' });
      c.outline.forEach(function (o) {
        var box = h('div', { class: 'dc-sect', hidden: true });
        var btn = h('button', { class: 'dc-oi lv-' + o.level, type: 'button', 'aria-expanded': 'false', disabled: !o.section_id,
          title: o.section_id ? null : '这一项没有单独的一节',
          on: { click: function () {
            if (!box.hidden) { box.hidden = true; btn.setAttribute('aria-expanded', 'false'); return; }
            box.hidden = false; btn.setAttribute('aria-expanded', 'true');
            if (box.dataset.done) return;
            box.textContent = '正在读取…';
            return api('GET', '/api/kb/sections/' + encodeURIComponent(o.section_id)).then(function (d) {
              d = d || {};
              box.dataset.done = '1';
              box.textContent = str(d.text) || '这一节没有文字。';
            }, function (ex) { box.textContent = (ex && ex.message) || '没有读到这一节。'; });
          } } },
          h('span', { class: 'dc-ot', text: o.title }), o.loc && o.loc !== o.title ? h('span', { class: 'dc-ol', text: o.loc }) : null);
        ol.appendChild(h('li', {}, btn, box));
      });
      olSec.appendChild(ol);
    }
    scroll.appendChild(olSec);
    if (c.card_at) scroll.appendChild(h('p', { class: 'small muted dc-foot', text: '卡片更新于 ' + formatTime(c.card_at) }));
  }

  var partsCache = {};
  /** 切片预览：这份文档被切成了哪些片段（出处、标题路径、大小、原文）。 */
  function loadParts(docId, cell) {
    var p = partsCache[docId] ? Promise.resolve(partsCache[docId])
      : api('GET', '/api/kb/docs/' + encodeURIComponent(docId) + '/parts').then(function (d) { return (partsCache[docId] = asList(d, 'parts')); });
    return p.then(function (parts) {
      clear(cell);
      if (!parts.length) { cell.appendChild(h('p', { class: 'muted small', text: '这份文档没有切出片段。' })); return; }
      var limit = 40;
      var ol = h('ol', { class: 'parts' });
      function draw() {
        clear(ol);
        parts.slice(0, limit).forEach(function (x, i) {
          ol.appendChild(h('li', { class: 'part' },
            h('div', { class: 'part-head' },
              h('span', { class: 'part-n mono', text: String(x.seq != null ? x.seq : i + 1) }),
              h('span', { class: 'part-loc', text: str(x.loc) }),
              x.heading && x.heading !== x.loc ? h('span', { class: 'part-heading', text: str(x.heading) }) : null,
              x.tokens ? h('span', { class: 'part-tokens mono', text: groupNum(x.tokens) + ' 词元' }) : null),
            h('div', { class: 'part-text', text: clip(str(x.text), 600) })));
        });
      }
      draw();
      cell.appendChild(h('p', { class: 'muted small parts-sum', text: '切成了 ' + parts.length + ' 个片段。每个片段带着它的出处和标题，检索时命中的就是这些。' }));
      cell.appendChild(ol);
      if (parts.length > limit) {
        var more = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '再显示 40 个', on: { click: function () {
          limit += 40; draw(); if (limit >= parts.length) more.hidden = true;
        } } });
        cell.appendChild(more);
      }
    }, function (e) {
      clear(cell);
      cell.appendChild(h('p', { class: 'form-error', text: (e && e.message) || '没有读到片段。' }));
    });
  }

  /* ---------------- 设置页：语义检索 ---------------- */

  function semanticSection(conf) {
    var emb = Object.assign({ base_url: '', model: '', api_key: '' }, conf.embedding || {});
    var rr = Object.assign({ base_url: '', model: '', api_key: '' }, conf.rerank || {});
    var kb = conf.kb || {};
    var caps = S.caps || {};
    var sec = section('语义检索', '接上内网的向量模型后，问法和资料里的写法不一样也能找到。不接也能用，只是退回关键词检索。');
    var g = gate('semantic_search');
    if (g.ok === false && (g.reason || g.fallback)) {
      sec.appendChild(h('div', { class: 'feature-off', role: 'note' },
        h('span', { class: 'feature-off-text', text: g.reason || '「语义检索」现在不能用。' }),
        g.fallback ? h('span', { class: 'feature-off-fallback', text: g.fallback }) : null));
    }
    function inp(obj, key, ph, cls, type) {
      return h('input', { type: type || 'text', class: cls || '', value: str(obj[key]), placeholder: ph, 'aria-label': ph,
        on: { input: function (ev) { obj[key] = ev.target.value; } } });
    }
    sec.appendChild(h('div', { class: 'kv-caption', text: '向量模型' }));
    sec.appendChild(h('div', { class: 'ep ep3' },
      field('地址', inp(emb, 'base_url', '管理员给的地址，以 /v1 结尾', 'mono')),
      field('模型', inp(emb, 'model', '管理员给的模型名', 'mono')),
      field('密钥', inp(emb, 'api_key', '没有可留空', 'mono', 'password'))));
    var testOut = h('div', { class: 'test-out' });
    sec.appendChild(h('div', { class: 'kv-caption', text: '重排模型（可不填）' }));
    sec.appendChild(h('div', { class: 'ep ep3' },
      field('地址', inp(rr, 'base_url', '管理员给的地址，以 /v1 结尾', 'mono')),
      field('模型', inp(rr, 'model', '管理员给的模型名', 'mono')),
      field('密钥', inp(rr, 'api_key', '没有可留空', 'mono', 'password'))));
    var topK = h('input', { type: 'number', min: '1', max: '20', value: String(kb.top_k || 5), class: 'num-input', 'aria-label': '每次检索取几条' });
    sec.appendChild(field('每次检索取几条', topK, '上下文小的本地模型少取几条。默认 5。'));
    var e = caps.embedding;
    var facts = h('dl', { class: 'about' },
      h('dt', { text: '向量库' }), h('dd', { text: e && e.kb_engine ? kbEngineText(e.kb_engine) : (kb.engine && kb.engine !== 'auto' ? kbEngineText(kb.engine) : '未知') }));
    if (e && e.model) append(facts, [h('dt', { text: '现在' }), h('dd', { text: embeddingLine(e) })]);
    sec.appendChild(facts);
    if (kb.engine === 'auto' || !kb.engine) sec.appendChild(h('p', { class: 'small muted', text: '装了 LangChain 那几个组件就用 Chroma，否则用内置的。换了向量模型后要在知识库里"重新收录"，旧的向量作废。' }));
    var oldModel = str(emb.model);
    sec.appendChild(h('div', { class: 'form-actions' },
      h('button', { class: 'btn btn-primary', type: 'button', text: '保存', on: { click: function () {
        var k = parseInt(topK.value, 10);
        if (!(k >= 1 && k <= 20)) throw new Error('每次检索取几条：填 1 到 20。');
        var body = {
          embedding: { engine: emb.base_url.trim() ? 'openai' : 'off', base_url: emb.base_url.trim(), model: emb.model.trim(), api_key: emb.api_key },
          rerank: { engine: rr.base_url.trim() ? 'vllm' : 'off', base_url: rr.base_url.trim(), model: rr.model.trim(), api_key: rr.api_key },
          kb: { top_k: k }
        };
        return api('POST', '/api/settings', body).then(function () {
          var changed = oldModel && oldModel !== emb.model.trim();
          oldModel = emb.model.trim();
          toast(changed ? '已保存。换了向量模型，到知识库里点"重新收录"才能用上。' : '已保存。', 'info');
          loadCaps();
        });
      } } }),
      h('button', { class: 'btn lock-ok', type: 'button', text: '测试', on: { click: function (ev) {
        var b = ev.currentTarget;
        b.disabled = true;
        clear(testOut);
        testOut.appendChild(h('p', { class: 'muted small', text: '正在算一个向量试试…' }));
        return api('POST', '/api/settings/test_embedding', { base_url: emb.base_url.trim(), model: emb.model.trim(), api_key: emb.api_key }).then(function (r) {
          b.disabled = false;
          clear(testOut);
          r = r || {};
          testOut.appendChild(h('div', { class: 'test-row ' + (r.ok ? 'is-ok' : 'is-bad') },
            h('span', { class: 'mono', text: emb.model || '向量模型' }),
            h('span', { class: 'test-state', text: r.ok ? '通了' : '不通' }),
            h('span', { class: 'small muted', text: r.ok ? [r.dims ? r.dims + ' 维' : '', typeof r.ms === 'number' ? '用时 ' + Math.round(r.ms) + ' 毫秒' : ''].filter(Boolean).join('，')
              : str(r.error || r.detail) })));
        }, function (ex) { b.disabled = false; clear(testOut); throw ex; });
      } } })));
    sec.appendChild(testOut);
    return sec;
  }

  /* ---------------- 新任务首页 ---------------- */

  function renderHome() {
    setText($('home-greet'), greeting(new Date().getHours()));
    // 问候下面那行和输入框提示：从 /api/state 的 modes 里取；老后端照旧
    var wm = findModeById(S.modes, S.mode);
    setText($('home-sub'), wm && wm.prompt_line ? wm.prompt_line : '想做什么？');
    var hin = $('home-input');
    if (hin) hin.placeholder = (wm && wm.placeholder ? wm.placeholder.replace(/[。.]\s*$/, '') : '问点什么，或者说一件要做的事') + '。@ 引用工作区文件，/ 查看指令';
    renderHomeSetup();
    renderHomeKb();
    renderHomeGuide();
    renderScopeChips('home');
    renderDeep();
    renderFolderTags();
    renderFiles('home');
    renderThumbs('home');
    renderTemplates();
    renderModeButtons();
    updateSendBtn('home');
    var input = $('home-input');
    if (input) setTimeout(function () { if (S.route === 'home' && !S.tplForm.home && !SL.card) { try { input.focus(); } catch (e) { /* 忽略 */ } } }, 0);
  }

  /** 新对话页：一个模型都还没添加时，问候下面放一句话和一个按钮（版本 34：程序不再预填模型）。 */
  function renderHomeSetup() {
    var box = $('home-setup');
    if (!box) return;
    var need = needsModel(S.info);
    box.hidden = !need;
    if (!need || box.firstChild) return;
    box.appendChild(h('span', { class: 'home-setup-text', text: '还没有添加模型，现在不能对话。' }));
    box.appendChild(h('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '添加模型',
      on: { click: function () { S.modelAdd = true; go('#/settings/model'); } } }));
  }

  /* ---------- 新对话页的上手引导：这个模式怎么用、两种模式有什么不同 ----------
   * 起因：新用户不知道怎么用，问 Agent"CariAi 和 Hspace 的区别"还被反问。内容来自 /api/state 的 modes（agent/modes.py），
   * 老后端没有这些字段时整块不显示。点一句例子只是放进输入框，不发送。 */
  var guideCollapsed;
  function guideHidden() {
    if (guideCollapsed !== undefined) return guideCollapsed;
    try { return localStorage.getItem('ca.guide.modes') !== 'show'; } catch (e) { return true; }
  }
  function setGuideHidden(v) {
    guideCollapsed = v;
    try { localStorage.setItem('ca.guide.modes', v ? 'hide' : 'show'); } catch (e) { /* 本次会话仍可切换 */ }
    renderHomeGuide();
    var next = $('home-guide').querySelector(v ? '.guide-reopen' : '.guide-hide');
    if (next) next.focus();
  }

  /** 两种模式的对照：每种一句话、依据什么、现在是哪个。返回 [{id, name, intro, basis, current}]。 */
  function modeCompare(modes, cur) {
    return (modes || []).filter(function (m) { return m && m.intro; }).map(function (m) {
      return { id: m.id, name: m.name, intro: str(m.intro), basis: str(m.basis), current: m.id === cur };
    });
  }

  function renderHomeGuide() {
    var box = $('home-guide');
    if (!box) return;
    var m = findModeById(S.modes, S.mode);
    var ex = m && m.examples && m.examples.length ? m.examples : null;
    var cmp = modeCompare(S.modes, S.mode);
    // 内容没变就不重画：这一页会被反复刷新，重画会让例子那几行的进场动效一遍遍重放
    var sig = S.mode + '|' + (guideHidden() ? 1 : 0) + '|' + (ex ? ex.length : 0) + '|' + cmp.length;
    if (box.getAttribute('data-sig') === sig) return;
    box.setAttribute('data-sig', sig);
    clear(box);
    box.hidden = !ex && cmp.length < 2;
    if (box.hidden) return;
    var head = h('div', { class: 'guide-head' });
    if (ex) {
      head.appendChild(h('span', { text: '快速开始' }));
      box.appendChild(head);
      var symbols = S.mode === 'hspace' ? ['book', 'monitor', 'copy', 'search'] : ['copy', 'monitor', 'globe', 'clock'];
      var list = h('div', { class: 'guide-list', role: 'group', 'aria-label': '可以这样说' });
      ex.forEach(function (e, i) {
        list.appendChild(h('button', { class: 'guide-row', type: 'button', style: 'animation-delay:' + (60 + i * 45) + 'ms', title: str(e.say) + '（点击填入，不会发送）',
          on: { click: function () { setInput('home', str(e.say)); } } },
          h('span', { class: 'guide-icon', 'aria-hidden': 'true' }, icon(symbols[i] || 'spark', 20)),
          h('span', { class: 'guide-copy' }, h('span', { class: 'guide-label', text: str(e.label) }),
            h('span', { class: 'guide-say', text: str(e.say) }))));
      });
      box.appendChild(list);
    }
    if (cmp.length < 2) return;
    if (guideHidden()) {
      (ex ? head : box).appendChild(h('button', { class: 'guide-reopen', type: 'button', 'aria-expanded': 'false',
        title: cmp[0].name + ' 和 ' + cmp[1].name + ' 有什么不同？',
        on: { click: function () { setGuideHidden(false); } } }, icon('info', 15), '模式说明'));
      return;
    }
    var grid = h('div', { class: 'guide-modes' });
    cmp.forEach(function (c) {
      grid.appendChild(h('div', { class: 'guide-mode' + (c.current ? ' is-current' : '') },
        h('p', { class: 'guide-mode-name' }, h('span', { text: c.name }),
          c.current ? h('span', { class: 'guide-now', text: '现在在这里' })
            : h('button', { class: 'linklike', type: 'button', text: '切到 ' + c.name, on: { click: function () { switchMode(c.id); } } })),
        h('p', { class: 'guide-mode-intro', text: c.intro }),
        c.basis ? h('p', { class: 'guide-mode-basis', text: c.basis }) : null));
    });
    box.appendChild(h('div', { class: 'guide-cmp' },
      h('p', { class: 'guide-head' }, h('span', { text: '两种模式有什么不同' }),
        h('button', { class: 'linklike guide-hide', type: 'button', 'aria-expanded': 'true', text: '收起说明', on: { click: function () { setGuideHidden(true); } } })),
      grid,
      h('p', { class: 'guide-tip', text: '拿不准就用 CariAi；要它按公司的资料回答，用 Hspace。左上角随时能切，两边的对话记录分开。' })));
  }

  function renderTemplates() {
    var roles = $('tpl-roles'), list = $('tpl-list'), box = $('templates'), sug = $('tpl-suggest'), full = $('tpl-full');
    if (!roles || !list || !sug) return;
    clear(roles); clear(list); clear(sug);
    if (!S.templates.length) { show(box, false); return; }
    show(box, true);
    if (S.tplRole >= S.templates.length) S.tplRole = 0;

    function fill(t) { return useTemplate('home', t); }

    // 输入框下面一行建议，最多 4 个；末尾"更多"展开按岗位的完整列表
    pickSuggestions(S.templates, 4).forEach(function (t) {
      var np = tplParams(t).length;
      sug.appendChild(h('button', { class: 'tpl-chip' + (np ? ' has-params' : ''), type: 'button', title: clip(t.prompt, 120) + '\n先预览，不自动发送',
        'aria-haspopup': 'dialog', on: { click: function () { fill(t); } } }, h('span', { text: t.title }),
        tplSourceText(t.source) ? h('span', { class: 'tpl-src', text: tplSourceText(t.source) }) : null));
    });
    sug.appendChild(h('button', { class: 'tpl-chip tpl-find', type: 'button', 'aria-haspopup': 'dialog',
      title: '搜索和预览提示词模板（/模板）', on: { click: function () { return browseTemplates('home'); } } },
      icon('search', 13), h('span', { text: '全部模板' })));
    sug.appendChild(h('button', { class: 'tpl-chip tpl-more', type: 'button', 'aria-expanded': S.tplMore ? 'true' : 'false',
      'aria-controls': 'tpl-full', text: S.tplMore ? '收起' : '按岗位',
      on: { click: function () {
        S.tplMore = !S.tplMore;
        renderTemplates();
        var b = $('tpl-suggest') && $('tpl-suggest').querySelector('.tpl-more');
        if (b) b.focus();
      } } }));
    show(full, S.tplMore);
    if (!S.tplMore) return;

    S.templates.forEach(function (g, i) {
      var sel = i === S.tplRole;
      roles.appendChild(h('button', { class: 'tpl-role', type: 'button', role: 'tab', 'aria-selected': sel ? 'true' : 'false',
        tabindex: sel ? '0' : '-1', text: g.role,
        on: {
          click: function () { S.tplRole = i; renderTemplates(); var b = $('tpl-roles').children[i]; if (b) b.focus(); },
          keydown: function (e) {
            var n = S.templates.length;
            if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
              e.preventDefault();
              S.tplRole = (S.tplRole + (e.key === 'ArrowRight' ? 1 : n - 1)) % n;
              renderTemplates();
              var b = $('tpl-roles').children[S.tplRole]; if (b) b.focus();
            }
          }
        } }));
    });
    S.templates[S.tplRole].items.forEach(function (t) {
      list.appendChild(h('button', { class: 'tpl', type: 'button', title: '先预览提示词，不自动发送', 'aria-haspopup': 'dialog', on: { click: function () { fill(t); } } },
        h('span', { class: 'tpl-title' }, h('span', { text: t.title }), tplSourceText(t.source) ? h('span', { class: 'tpl-src', text: tplSourceText(t.source) }) : null),
        h('span', { class: 'tpl-prompt', text: clip(t.prompt.replace(/\{\{\s*([^{}:：?？]*)[^{}]*\}\}/g, '「$1」'), 90) })));
    });
  }

  /* ---------- 提示词模板：挑选、预览、验证、写入当前草稿 ---------- */

  function templateBox(which, title) {
    var box = $(which + '-tplform');
    clear(box);
    box.hidden = false;
    box.setAttribute('aria-label', title);
    box.oncancel = function (e) { e.preventDefault(); closeTplForm(which, true); };
    box.scrollTop = 0;
    return box;
  }

  function templateHeader(which, title, hint) {
    return h('div', { class: 'tf-head' },
      h('div', { class: 'tf-heading' }, h('div', { class: 'tf-title', text: title }), h('div', { class: 'tf-sub', text: hint })),
      h('button', { class: 'toast-x', type: 'button', 'aria-label': '关闭模板', title: '关闭（Esc）', text: '×',
        on: { click: function () { closeTplForm(which, true); } } }));
  }

  function showTemplateBox(box, first) {
    if (!box.open) box.showModal();
    if (first) first.focus();
  }

  function closeTplForm(which, focusBack) {
    var box = $(which + '-tplform');
    S.tplForm[which] = null;
    if (box) { if (box.open) box.close(); box.hidden = true; clear(box); }
    if (focusBack && composerFor(which).input) composerFor(which).input.focus();
  }

  function browseTemplates(which, previous) {
    var key = S.draftKey[which], mode = S.mode;
    var waiting = { search: true };
    S.tplForm[which] = waiting;
    var ready = S.templates.length ? Promise.resolve() : loadTemplates();
    return ready.then(function () {
      if (S.tplForm[which] !== waiting || S.draftKey[which] !== key || mode !== S.mode) return;
      var box = templateBox(which, '提示词模板');
      var filter = h('input', { type: 'search', class: 'tf-search', 'aria-label': '搜索模板', placeholder: '搜索名称、岗位或提示词', value: previous && previous.q || '' });
      var group = h('select', { 'aria-label': '按岗位筛选' }, h('option', { value: '', text: '全部岗位' }));
      S.templates.forEach(function (g) { group.appendChild(h('option', { value: g.role, text: g.role })); });
      group.value = previous && previous.role || '';
      var results = h('div', { class: 'tpl-results' }), count = h('div', { class: 'tf-count', role: 'status' });
      append(box, [templateHeader(which, '提示词模板', '选一个预写提示词，预览和编辑后放进草稿，不自动发送。'),
        h('div', { class: 'tf-filters' }, filter, group), count, results]);
      function update() {
        clear(results);
        var q = filter.value.trim().toLowerCase(), n = 0;
        S.templates.forEach(function (g) {
          if (group.value && group.value !== g.role) return;
          g.items.forEach(function (t) {
            var source = tplSourceText(t.source) || '内置';
            var snippet = str(t.prompt).replace(/\{\{\s*([^{}:：?？]*)[^{}]*\}\}/g, '「$1」');
            if (q && [t.title, g.role, source, snippet].join(' ').toLowerCase().indexOf(q) < 0) return;
            var fields = tplParams(t).length;
            results.appendChild(h('button', { class: 'tpl-result', type: 'button',
              on: { click: function () { useTemplate(which, t, { q: filter.value, role: group.value }); } } },
              h('span', { class: 'tf-row' }, h('span', { class: 'tf-name', text: t.title }),
                h('span', { class: 'tf-badge', text: fields ? fields + ' 项填空' : '可编辑' })),
              h('span', { class: 'tf-sample', text: snippet }),
              h('span', { class: 'tf-meta', text: g.role + ' · ' + source })));
            n++;
          });
        });
        count.textContent = n ? n + ' 个模板' : !S.templates.length ? '当前模式暂无可用模板。' : '没有匹配的模板，请换个关键词。';
        results.scrollTop = 0;
      }
      filter.addEventListener('input', update);
      group.addEventListener('change', update);
      box.onkeydown = function (e) {
        if (e.isComposing || e.keyCode === 229 || e.target === group) return;
        var all = Array.from(results.querySelectorAll('.tpl-result'));
        if (e.target === filter && e.key === 'Enter') { e.preventDefault(); if (all.length) all[0].click(); }
        if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && all.length) {
          e.preventDefault();
          var i = all.indexOf(e.target) + (e.key === 'ArrowDown' ? 1 : -1);
          (i < 0 ? filter : all[Math.min(i, all.length - 1)]).focus();
        }
      };
      update();
      showTemplateBox(box, filter);
    });
  }

  function useTemplate(which, t, from) {
    if (!t) return;
    var params = tplParams(t), values = Object.create(null);
    params.forEach(function (p) { values[p.name] = p['default'] || ''; });
    var st = { tpl: t, params: params, values: values, ws: S.wsId, key: S.draftKey[which], from: from, busy: false };
    S.tplForm[which] = st;
    drawTplForm(which, st);
  }

  // 和 @ 共用工作区检索。只展示相对路径；在加入草稿前由后端再次验证。
  function templateFiles(which, st, field, wrap) {
    var id = field.id + '-list', timer, seq = 0, selected = -1, rows = [];
    var list = h('div', { class: 'tf-files', id: id, role: 'listbox', 'aria-label': '工作区文件', hidden: true });
    wrap.appendChild(list);
    field.setAttribute('role', 'combobox');
    field.setAttribute('aria-expanded', 'false');
    field.setAttribute('aria-autocomplete', 'list');
    field.setAttribute('aria-controls', id);
    function hide() {
      clearTimeout(timer);
      seq++;
      list.hidden = true;
      selected = -1;
      rows = [];
      field.setAttribute('aria-expanded', 'false');
      field.removeAttribute('aria-activedescendant');
    }
    function pick(row) {
      field.value = row.path + (row.dir ? '/' : '');
      field.dispatchEvent(new Event('input', { bubbles: true }));
      if (!row.dir) hide();
      field.focus();
    }
    function update() {
      hide();
      var my = seq, q = field.value.replace(/\\/g, '/'), i = q.lastIndexOf('/');
      timer = setTimeout(function () {
        if (S.tplForm[which] !== st || st.ws !== S.wsId) return;
        api('GET', apiUrl('/api/files', { workspace: st.ws, path: q.slice(0, i + 1) || '.', suggest: 1, q: q.slice(i + 1) })).then(function (d) {
          if (my !== seq || S.tplForm[which] !== st || st.ws !== S.wsId || document.activeElement !== field) return;
          clear(list);
          var items = S.files[which].filter(function (f) {
            return f.state === 'done' && f.ws === st.ws && f.path.toLowerCase().indexOf(q.toLowerCase()) >= 0;
          }).concat((d.items || []).map(function (x) { return { path: x.path || q.slice(0, i + 1) + x.name, dir: x.dir }; }));
          var seen = new Set();
          items.forEach(function (r) {
            if (seen.has(r.path) || rows.length >= 12) return;
            seen.add(r.path);
            rows.push(r);
            list.appendChild(h('button', { type: 'button', role: 'option', id: id + '-' + (rows.length - 1),
              tabindex: '-1', 'aria-selected': 'false', title: r.path, text: r.path + (r.dir ? '/' : ''),
              on: { mousedown: function (e) { e.preventDefault(); }, click: function () { pick(r); } } }));
          });
          if (!rows.length || d.truncated) list.appendChild(h('span', { class: 'tf-sub', text: fileSearchNotice(d, rows.length) || '没有匹配文件' }));
          list.hidden = false;
          field.setAttribute('aria-expanded', 'true');
        }, function () { /* 可以继续键入，提交时校验完整路径。 */ });
      }, 105);
    }
    field.addEventListener('focus', update);
    field.addEventListener('input', update);
    field.addEventListener('blur', hide);
    field.addEventListener('keydown', function (e) {
      if (e.isComposing || e.keyCode === 229 || list.hidden) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); hide(); }
      if (rows.length && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
        e.preventDefault();
        var down = e.key === 'ArrowDown';
        selected = selected < 0 ? (down ? 0 : rows.length - 1) : (selected + (down ? 1 : rows.length - 1)) % rows.length;
        var opts = list.querySelectorAll('[role="option"]');
        opts.forEach(function (opt, n) { opt.setAttribute('aria-selected', String(n === selected)); });
        opts[selected].scrollIntoView({ block: 'nearest' });
        field.setAttribute('aria-activedescendant', opts[selected].id);
      }
      if (selected >= 0 && (e.key === 'Enter' || (e.key === 'Tab' && !e.shiftKey))) {
        e.preventDefault();
        pick(rows[selected]);
      }
    });
  }

  function drawTplForm(which, st) {
    var box = templateBox(which, st.tpl.title), input = composerFor(which).input, controls = Object.create(null);
    box.onkeydown = null;
    var form = h('form', { class: 'tf', autocomplete: 'off', novalidate: true });
    var subtitle = [st.tpl.role, tplSourceText(st.tpl.source) || '内置', st.params.length ? st.params.length + ' 项填空' : '提示词模板'].filter(Boolean);
    var head = templateHeader(which, st.tpl.title, subtitle.join(' · '));
    var grid = h('div', { class: 'tf-grid' });
    var error = h('p', { class: 'form-error', role: 'alert', hidden: true });
    var preview = h('textarea', { class: 'tf-preview', rows: 5, 'aria-label': '提示词预览', spellcheck: 'false' });
    var status = h('span', { class: 'tf-sub' });
    var reset = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', hidden: true, text: '恢复预览',
      on: { click: function () { st.edited = false; update(); } } });
    var submit = h('button', { class: 'btn btn-primary btn-sm', type: 'submit', text: input.value ? '追加到草稿' : '放进输入框' });
    function update() {
      error.hidden = true;
      var missing = tplMissing(st.params, st.values);
      preview.readOnly = !!missing.length;
      if (!st.edited) {
        preview.value = renderTpl(st.tpl.prompt, st.values, true, st.params);
      }
      reset.hidden = !st.edited;
      var dirty = st.edited && st.atEdit !== JSON.stringify(st.values);
      status.textContent = dirty ? '填空已变化。请重新生成或修改下方预览。' :
        missing.length ? '还需填写 ' + missing.length + ' 项，填完可编辑' : st.edited ? '已编辑，仅用于本次' : '可直接编辑';
      reset.textContent = dirty ? '按填空重新生成' : '恢复预览';
      submit.disabled = st.busy || !!dirty;
    }
    preview.addEventListener('input', function () {
      st.edited = true;
      st.atEdit = JSON.stringify(st.values);
      update();
    });
    st.params.forEach(function (p, i) {
      var id = which + '-tf-' + i;
      var attrs = { id: id, 'aria-required': String(!!p.required), 'aria-describedby': id + '-err' };
      var ctl;
      if (p.type === 'choice' || p.type === 'library') {
        var opts = p.type === 'choice' ? p.options : (S.libs || []).map(function (l) { return l.name; });
        ctl = h('select', attrs, h('option', { value: '', text: p.required ? '请选择' : '不选' }),
          opts.map(function (o) { return h('option', { value: o, text: o }); }));
      } else {
        ctl = h('input', Object.assign(attrs, { type: ['month', 'date', 'number'].indexOf(p.type) >= 0 ? p.type : 'text',
          step: p.type === 'number' ? 'any' : null, autocomplete: 'off',
          placeholder: p.type === 'file' ? '搜索工作区文件或填相对路径' : p.type === 'month' ? '例如 2026-10' : '填写' + p.label }));
      }
      ctl.value = st.values[p.name];
      var msg = h('span', { class: 'tf-err', id: id + '-err', hidden: true });
      var wrap = h('div', { class: 'tf-ctl' }, ctl, msg);
      controls[p.name] = { ctl: ctl, msg: msg };
      ctl.addEventListener(ctl.tagName === 'SELECT' ? 'change' : 'input', function () {
        st.values[p.name] = ctl.value;
        msg.hidden = true;
        ctl.removeAttribute('aria-invalid');
        update();
      });
      if (p.type === 'file') templateFiles(which, st, ctl, wrap);
      append(grid, [h('label', { class: 'tf-label', 'for': id }, p.label,
        h('span', { class: 'tf-opt', text: p.required ? '必填' : '选填' })), wrap]);
    });
    function invalid(name, why) {
      var c = controls[name];
      if (c) { c.ctl.setAttribute('aria-invalid', 'true'); c.msg.textContent = why; c.msg.hidden = false; }
    }
    function focusBad() {
      var bad = form.querySelector('[aria-invalid=true]');
      if (bad) bad.focus();
    }
    var fileFields = st.params.some(function (p) { return p.type === 'file'; });
    append(form, [head, st.params.length ? grid : null,
      fileFields ? h('p', { class: 'tf-sub tf-file-note', text: '所填文件将作为 @ 引用加入草稿，不复制文件。' }) : null,
      h('div', { class: 'tf-preview-label' }, h('span', { text: '提示词预览' }), status, reset), preview, error,
      h('div', { class: 'tf-notice' }, icon('info', 14), h('span', { text: '只填入草稿，不自动发送。发送前还可以继续修改。' })),
      h('div', { class: 'tf-acts' },
        h('button', { class: 'btn btn-ghost btn-sm tf-back', type: 'button', text: '全部模板', on: { click: function () { return browseTemplates(which, st.from); } } }),
        h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '取消', on: { click: function () { closeTplForm(which, true); } } }), submit)]);
    form.addEventListener('submit', guard(function (e) {
      e.preventDefault();
      if (submit.disabled || st.busy || S.tplForm[which] !== st) return;
      var missing = tplMissing(st.params, st.values);
      if (missing.length) {
        missing.forEach(function (name) { invalid(name, '请填写'); });
        focusBad();
        return;
      }
      if (!preview.value.trim()) { error.textContent = '请填写提示词。'; error.hidden = false; preview.focus(); return; }
      st.busy = true;
      submit.disabled = true;
      var snap = JSON.stringify(st.values), custom = st.edited ? preview.value : null;
      return renderTemplateText(st, fileFields).then(function (result) {
        if (S.tplForm[which] !== st || S.draftKey[which] !== st.key || S.wsId !== st.ws) return;
        if (snap !== JSON.stringify(st.values) || custom !== (st.edited ? preview.value : null)) {
          throw new Error('内容已变化，请检查后重新确认。');
        }
        if (result.files && result.files.length && !addReferences(which, result.files.map(function (path) { return { path: path }; }))) {
          throw new Error('加上现有附件会超过 20 份，请先移除部分文件。');
        }
        var value = (input.value ? input.value + (/\n$/.test(input.value) ? '' : '\n') : '') + (custom === null ? result.text : custom);
        closeTplForm(which);
        setInput(which, value);
        // 模板是草稿。即使首行恰好像 /mode 等指令，也只作为文字发送。
        SL.off[which] = !!parseSlash(value);
      }).catch(function (ex) {
        if (S.tplForm[which] !== st) return;
        var dd = ex.data || {};
        (dd.missing || []).forEach(function (n) { invalid(n, '请填写'); });
        (dd.invalid || []).forEach(function (x) { invalid(x.name, x.why || '请检查格式'); });
        error.textContent = ex.message || '没有填进去，再试一次。';
        error.hidden = false;
        focusBad();
      }).finally(function () {
        st.busy = false;
        if (S.tplForm[which] === st) submit.disabled = !!(st.edited && st.atEdit !== JSON.stringify(st.values));
      });
    }));
    update();
    box.appendChild(form);
    showTemplateBox(box, form.querySelector('input, select') || preview);
  }

  function renderTemplateText(st, fileFields) {
    var t = st.tpl, local = function () { return { text: renderTpl(t.prompt, st.values), files: [] }; };
    if (!st.params.length) return Promise.resolve({ text: t.prompt, files: [] });
    var body = t.id && t.source ? { id: t.id } : { prompt: t.prompt, params: t.params };
    body.values = st.values;
    if (fileFields) body.workspace_id = st.ws;
    return api('POST', '/api/templates/render', body).then(function (d) {
      if (fileFields && (!d || !Array.isArray(d.files))) throw new Error('请更新本机程序后再使用文件填空。');
      return d && typeof d.text === 'string' ? d : local();
    }, function (e) {
      if (!fileFields && (e.missing || (e.status === 404 && /没有这个接口/.test(e.message)))) return local();
      throw e;
    });
  }

  /* ---------------- 添加工作文件夹 ---------------- */

  function renderOnboard() {
    var first = !S.workspaces.length;
    var view = $('view-onboard');
    if (!view) return;
    var title = view.querySelector('h1');
    if (title) title.textContent = first ? '先选一个文件夹' : '添加文件夹';
    var err = $('onboard-error');
    if (err) err.hidden = true;
    var cancel = $('onboard-cancel');
    if (!first && !cancel) {
      var actions = view.querySelector('.form-actions');
      if (actions) actions.appendChild(h('button', { id: 'onboard-cancel', class: 'btn btn-ghost', type: 'button', text: '算了',
        on: { click: function () { go('#/new'); } } }));
    } else if (first && cancel) {
      cancel.parentNode.removeChild(cancel);
    }
    var name = $('onboard-name');
    if (name) setTimeout(function () { try { name.focus(); } catch (e) { /* 忽略 */ } }, 0);
  }

  function submitOnboard(e) {
    if (e) e.preventDefault();
    var name = $('onboard-name'), path = $('onboard-path'), err = $('onboard-error'), btn = $('onboard-submit');
    var n = name ? name.value.trim() : '', p = path ? path.value.trim() : '';
    if (!p) { if (err) { err.textContent = '请填写文件夹路径。'; err.hidden = false; } return; }
    if (!n) n = fileName(p) || '文件夹';
    if (btn) btn.disabled = true;
    return api('POST', '/api/workspaces', { name: n, path: p }).then(function (w) {
      if (btn) btn.disabled = false;
      w = w && w.workspace ? w.workspace : w;
      if (!w || !w.id) throw new Error('添加没有成功，请再试一次。');
      S.workspaces.push(w);
      if (name) name.value = '';
      if (path) path.value = '';
      setWorkspace(w.id);
    }, function (ex) {
      if (btn) btn.disabled = false;
      if (err) { err.textContent = (ex && ex.message) || '添加没有成功。'; err.hidden = false; }
    });
  }

  /* ---------------- 其他页面 ---------------- */

  var pageToken = 0;

  function renderPage(name, arg) {
    S.kbLive = null;
    S.pageName = name;
    S.settingsNav = null;
    var oldCrumb = document.querySelector('.page-head .crumb');
    if (oldCrumb) oldCrumb.parentNode.removeChild(oldCrumb);
    var meta = PAGES[name];
    setText($('page-title'), meta.title);
    var sub = $('page-sub');
    setText(sub, meta.sub);
    show(sub, !!meta.sub);
    var body = clear($('page-body'));
    if (!body) return;
    var my = ++pageToken;
    body.appendChild(h('p', { class: 'muted', text: '正在加载…' }));
    var fn = { kb: pageLibraries, memory: pageMemory, schedule: pageSchedule, skills: pageSkills, settings: pageSettings }[name];
    var r;
    try { r = fn(body, function () { return my === pageToken && S.route === 'page'; }, arg); } catch (e) { r = Promise.reject(e); }
    return Promise.resolve(r).then(null, function (e) {
      if (my !== pageToken) return;
      clear(body);
      body.appendChild(h('p', { class: 'form-error', role: 'alert', text: (e && e.message) || '加载失败。' }));
      body.appendChild(h('button', { class: 'btn', type: 'button', text: '重新加载', on: { click: function () { renderPage(name, arg); } } }));
    });
  }

  function asList(d, key) {
    if (Array.isArray(d)) return d;
    if (d && Array.isArray(d[key])) return d[key];
    if (d && Array.isArray(d.items)) return d.items;
    return [];
  }

  function section(title, desc) {
    var s = h('section', { class: 'panel' }, h('h2', { class: 'panel-title', text: title }));
    if (desc) s.appendChild(h('p', { class: 'panel-desc', text: desc }));
    return s;
  }

  function emptyRow(text) { return h('p', { class: 'list-empty', text: text }); }

  function inlineForm(fields, submitLabel, onSubmit) {
    var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
    var btn = h('button', { class: 'btn btn-primary', type: 'submit', text: submitLabel });
    var form = h('form', { class: 'form form-inline', autocomplete: 'off' }, fields, h('div', { class: 'form-actions' }, btn), err);
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      err.hidden = true;
      btn.disabled = true;
      var r;
      try { r = onSubmit(); } catch (ex) { r = Promise.reject(ex); }
      Promise.resolve(r).then(function () { btn.disabled = false; }, function (ex) {
        btn.disabled = false;
        err.textContent = (ex && ex.message) || '没有成功。';
        err.hidden = false;
      });
    });
    return form;
  }

  function field(label, control, help) {
    return h('label', { class: 'field' }, h('span', { class: 'field-label', text: label }), control,
      help ? h('span', { class: 'field-help', text: help }) : null);
  }

  function confirmThen(msg, fn) {
    return function () { if (window.confirm(msg)) return fn(); };
  }

  // 资料
  function pageKb(body, alive) {
    return api('GET', apiUrl('/api/kb', { workspace: S.wsId })).then(function (d) {
      if (!alive()) return;
      clear(body);
      var docs = asList(d, 'docs');
      var path = h('input', { type: 'text', class: 'mono', placeholder: '例如：制度/  或  合同/框架协议.pdf', required: true });

      var add = section('导入', '填文件夹里的文件或子文件夹路径。支持 Word、PDF、Excel、PPT、Markdown、文本。导入一个文件夹会包含里面所有文件。');
      add.appendChild(inlineForm([field('路径', path)], '导入', function () {
        var p = path.value.trim();
        if (!p) throw new Error('请填写路径。');
        return api('POST', '/api/kb', { workspace_id: S.wsId, path: p }).then(function (r) {
          r = r || {};
          var msg = '导入了 ' + (r.indexed != null ? r.indexed : '若干') + ' 个文件' + (r.chunks != null ? '，共 ' + r.chunks + ' 段。' : '。');
          if (r.failed && r.failed.length) msg += ' 有 ' + r.failed.length + ' 个没导入成功：' + r.failed.map(str).join('；');
          path.value = '';
          return pageKb(body, alive).then(function () { toast(msg, 'info'); });
        });
      }));

      body.appendChild(add);

      var list = section('已导入的文档', docs.length ? '共 ' + docs.length + ' 个。' : '');
      if (!docs.length) list.appendChild(emptyRow('还没有导入任何文档。'));
      else {
        var tbl = h('table', { class: 'table' }, h('thead', {}, h('tr', {},
          h('th', { text: '文档' }), h('th', { class: 'num', text: '段数' }), h('th', { text: '导入时间' }), h('th', { class: 'act', text: '' }))));
        var tb = h('tbody');
        docs.forEach(function (doc) {
          tb.appendChild(h('tr', {},
            h('td', {}, h('div', { text: doc.title || fileName(doc.path) }), h('div', { class: 'mono small muted', text: doc.path })),
            h('td', { class: 'num mono', text: doc.chunks != null ? doc.chunks : '' }),
            h('td', { class: 'small', text: formatTime(doc.added) }),
            h('td', { class: 'act' }, h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '移除',
              on: { click: confirmThen('从资料库移除「' + (doc.title || doc.path) + '」？原文件不会被删除。', function () {
                return api('DELETE', '/api/kb/' + encodeURIComponent(doc.id)).then(function () { return pageKb(body, alive); });
              }) } }))));
        });
        tbl.appendChild(tb);
        list.appendChild(h('div', { class: 'table-wrap' }, tbl));
      }
      body.appendChild(list);
    });
  }

  // 记忆
  var MEM_COLS = [
    { target: 'user', title: '关于我', sub: '所有文件夹通用', empty: '还没有。比如你的职务、负责的范围、报告喜欢的格式。',
      ph: '例如：报告先给结论，再给明细，不超过一页。' },
    { target: 'workspace', title: '这个文件夹的笔记', sub: '', empty: '还没有。比如文件放在哪、怎么命名、统计口径。',
      ph: '例如：月度对账表放在“对账”文件夹，文件名带年月。' }
  ];

  function pageMemory(body, alive) {
    var wsId = S.wsId;
    var logReq = api('GET', apiUrl('/api/memories/log', { workspace: wsId, limit: 50 })).then(
      function (d) { return { rows: normalizeLog(d) }; },
      function (e) { return { error: e }; });
    return api('GET', apiUrl('/api/memories', { workspace: wsId })).then(function (d) {
      var mem = normalizeMemories(d, wsId);
      // 旧版程序没有"最近的改动"，不用等它
      return (mem.legacy ? Promise.resolve({ rows: [] }) : logReq).then(function (log) {
        if (!alive() || wsId !== S.wsId) return;
        drawMemoryPage(body, alive, mem, log);
      });
    });
  }

  function drawMemoryPage(body, alive, mem, log) {
    clear(body);
    function reload() { return alive() ? pageMemory(body, alive) : null; }

    if (mem.legacy) {
      body.appendChild(h('p', { class: 'mem-hint', text: '现在运行的是旧版 Agent 程序：只能添加和删除，看不到用量和最近的改动。重新运行启动脚本后就有了。' }));
    }

    // 1. 自动记忆开关
    if (mem.settings) {
      var auto = section('自动记忆', '开着时，Agent 会在对话后自己整理值得记住的内容；关掉后只在你明说“记住”时才记。');
      if (!mem.settings.enabled) {
        auto.appendChild(h('p', { class: 'mem-hint', text: '记忆功能在配置文件里关掉了：Agent 现在不读也不写记忆。' }));
      }
      var box = h('input', { type: 'checkbox', checked: mem.settings.auto, disabled: !mem.settings.enabled });
      var autoErr = h('p', { class: 'form-error', role: 'alert', hidden: true });
      box.addEventListener('change', guard(function () {
        var want = box.checked;
        box.disabled = true;
        autoErr.hidden = true;
        return api('POST', '/api/settings', { memory: { auto: want } }).then(function () {
          box.disabled = false;
          mem.settings.auto = want;
          toast(want ? '自动记忆已打开。' : '自动记忆已关闭。以后只在你明说“记住”时才记。', 'info');
        }, function (e) {
          box.disabled = false;
          box.checked = !want;
          autoErr.textContent = (e && e.message) || '没有改成。';
          autoErr.hidden = false;
        });
      }));
      auto.appendChild(h('label', { class: 'check mem-auto' }, box, h('span', { text: '自动整理值得记住的内容' })));
      auto.appendChild(autoErr);
      body.appendChild(auto);
    }

    // 2. 两个本子
    var cols = h('div', { class: 'mem-cols' });
    MEM_COLS.forEach(function (c) {
      var w = ws();
      cols.appendChild(memColumn(c, mem[c.target], mem.usage[c.target], c.target === 'workspace' && w ? w.name : c.sub, reload, mem.legacy));
    });
    body.appendChild(h('section', { class: 'panel mem-panel', 'aria-label': '记忆内容' }, cols));

    // 2b. 画像（版本 27，学 Honcho 的做法）：不是你说的，是对话之后在后台推出来的。能关、能改、能删
    if (mem.settings && mem.settings.profile !== null) body.appendChild(profileSection(mem, reload));

    // 3. 最近的改动
    if (!mem.legacy) body.appendChild(memLogSection(log, reload));
  }

  /** 记忆页的"画像"一节：开关、说明、已有的推断（能改能删，不能手工添加）。 */
  function profileSection(mem, reload) {
    var on = !!mem.settings.profile;
    var sec = section('画像', '你没有明说、但从对话里看得出来的做事习惯和关注点。对话之后在这台电脑上推导，不发到外面；'
      + '每条后面带着依据。它是推断，可能不准——不对的直接改或删；和你当时说的不一样时，以你说的为准。');
    sec.id = 'mem-profile';
    var box = h('input', { type: 'checkbox', checked: on, disabled: !mem.settings.enabled });
    var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
    box.addEventListener('change', guard(function () {
      var want = box.checked;
      box.disabled = true;
      err.hidden = true;
      return api('POST', '/api/settings', { memory: { profile: want } }).then(function () {
        toast(want ? '画像已打开：以后对话之后会顺带推导。' : '画像已关闭：不再推导，已有的也不再带进对话（还列在这里，可以删）。', 'info');
        return reload();
      }, function (e) {
        box.disabled = false;
        box.checked = !want;
        err.textContent = (e && e.message) || '没有改成。';
        err.hidden = false;
      });
    }));
    sec.appendChild(h('label', { class: 'check mem-auto' }, box, h('span', { text: '从对话里推导我的做事习惯和关注点' })));
    sec.appendChild(err);
    var ut = usageText(mem.usage.profile);
    if (ut && mem.profile.length) sec.appendChild(h('p', { class: 'muted small mono', text: ut }));
    if (mem.profile.length) {
      var ul = h('ul', { class: 'rows mem-list' });
      mem.profile.forEach(function (m) { ul.appendChild(memRow(m, reload, false)); });
      sec.appendChild(ul);
    } else {
      sec.appendChild(emptyRow(on ? '还没有。多聊几次、做几件事以后才看得出规律。' : '关着。'));
    }
    return sec;
  }

  function memColumn(c, entries, usage, sub, reload, legacy) {
    var col = h('section', { class: 'mem-col', 'aria-label': c.title });
    var ut = usageText(usage);
    var head = h('div', { class: 'mem-head' },
      h('h2', { class: 'panel-title', text: c.title }),
      sub ? h('span', { class: 'mem-sub', text: sub }) : null);
    col.appendChild(head);
    if (ut) {
      var pct = usagePct(usage);
      var fill = h('span', { class: 'meter-fill' });
      fill.style.width = pct + '%';
      col.appendChild(h('div', { class: 'mem-usage' + (pct >= 80 ? ' is-high' : ''),
        title: usage.used != null && usage.budget != null ? '大约 ' + usage.used + ' / ' + usage.budget + '（按字数估算）' : null },
        h('span', { class: 'meter', role: 'img', 'aria-label': ut }, fill),
        h('span', { class: 'mem-usage-text mono', text: ut })));
    }
    var ul = h('ul', { class: 'rows mem-list' });
    entries.forEach(function (m) { ul.appendChild(memRow(m, reload, legacy)); });
    if (entries.length) col.appendChild(ul);
    else col.appendChild(emptyRow(c.empty));

    // 栏底的添加框：出错时（重复、相近、满了、被拒绝）把后端那句话显示在框下面
    var text = h('textarea', { rows: 2, placeholder: c.ph, 'aria-label': '添加到「' + c.title + '」' });
    var form = inlineForm([text], '添加', function () {
      var t = text.value.trim();
      if (!t) { text.focus(); throw new Error('请写下要记住的内容。'); }
      return api('POST', '/api/memories', { text: t, target: c.target, workspace_id: c.target === 'workspace' ? S.wsId : null })
        .then(function () { text.value = ''; return reload(); });
    });
    form.classList.add('mem-add');
    text.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) {
        e.preventDefault();
        if (form.requestSubmit) form.requestSubmit(); else form.dispatchEvent(new Event('submit', { cancelable: true }));
      }
    });
    col.appendChild(form);
    return col;
  }

  /** 一条记忆。legacy：旧版程序没有修改接口，只给删除。 */
  function memRow(m, reload, legacy) {
    var li = h('li', { class: 'row mem-row' });

    function meta() {
      var src = originLabel(m.origin);
      var date = shortDate(m.updated || m.created);
      var srcEl = m.session_id
        ? h('button', { class: 'linklike', type: 'button', text: src, title: '打开记下它的那个对话',
            on: { click: function () { go('#/task/' + encodeURIComponent(m.session_id)); } } })
        : h('span', { text: src });
      return h('div', { class: 'small muted mem-meta' }, srcEl, date ? h('span', { text: ' · ' + date }) : null);
    }

    function viewMode(focusEdit) {
      clear(li);
      var editBtn = legacy ? null : h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '修改', 'aria-label': '修改这条：' + clip(m.text, 30),
        on: { click: editMode } });
      li.appendChild(h('div', { class: 'row-main' }, h('div', { class: 'row-text', text: m.text }), meta()));
      li.appendChild(h('div', { class: 'row-actions' }, editBtn,
        h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '删除', 'aria-label': '删除这条：' + clip(m.text, 30),
          on: { click: confirmThen('删除这条记忆？\n\n' + clip(m.text, 120), function () {
            return api('DELETE', '/api/memories/' + encodeURIComponent(m.id)).then(function (r) {
              var logId = r && r.log_id != null ? r.log_id : null;
              toast('已删除。', 'info', logId == null ? null : { label: '撤销', run: function () {
                return undoMemory(logId, function (ok) { if (ok === false) toast(S.memUndo[str(logId)].msg); if (ok) reload(); });
              } });
              return reload();
            });
          }) } })));
      if (focusEdit && editBtn) editBtn.focus();
    }

    function editMode() {
      clear(li);
      var ta = h('textarea', { rows: 2, value: m.text, 'aria-label': '修改这条记忆' });
      var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
      var save = h('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '保存' });
      var cancel = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '取消', on: { click: function () { viewMode(true); } } });
      function submit() {
        var t = ta.value.trim();
        if (!t) { err.textContent = '内容不能为空。不要这条的话，点取消再删除。'; err.hidden = false; return; }
        if (t === m.text) { viewMode(true); return; }
        save.disabled = true;
        err.hidden = true;
        return api('PATCH', '/api/memories/' + encodeURIComponent(m.id), { text: t }).then(function () {
          return reload();
        }, function (e) {
          save.disabled = false;
          err.textContent = (e && e.message) || '没有改成。';
          err.hidden = false;
          ta.focus();
        });
      }
      save.addEventListener('click', guard(submit));
      ta.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); viewMode(true); }
        else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) { e.preventDefault(); guard(submit)(); }
      });
      li.appendChild(h('div', { class: 'row-main mem-edit' }, ta,
        h('div', { class: 'form-actions' }, save, cancel, h('span', { class: 'muted small', text: 'Ctrl + 回车保存，Esc 取消' })), err));
      ta.focus();
    }

    viewMode(false);
    return li;
  }

  function memLogSection(log, reload) {
    var sec = section('最近的改动', '谁在什么时候改了记忆。点撤销可以改回去。');
    if (log.error) {
      sec.appendChild(emptyRow((log.error && log.error.message) || '没有读到改动记录。'));
      return sec;
    }
    var rows = log.rows || [];
    if (!rows.length) { sec.appendChild(emptyRow('还没有改动。')); return sec; }
    var ul = h('ul', { class: 'rows mem-log' });
    rows.forEach(function (r) {
      if (r.undone && r.id != null) S.memUndo[str(r.id)] = { state: 'done' };
      var u = S.memUndo[str(r.id)];
      var undone = r.undone || !!(u && u.state === 'done');
      var err = h('p', { class: 'form-error', role: 'alert', hidden: !(u && u.state === 'error'), text: u && u.state === 'error' ? u.msg : '' });
      var act = h('div', { class: 'row-actions' });
      if (undone) act.appendChild(h('span', { class: 'tag', text: '已撤销' }));
      else {
        var btn = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '撤销', 'aria-label': '撤销这次' + r.opLabel + '：' + clip(r.text, 30) });
        btn.addEventListener('click', guard(function () {
          btn.disabled = true;
          err.hidden = true;
          return undoMemory(r.id, function (ok) {
            if (ok === true) { reload(); return; }
            if (ok === false) {
              btn.disabled = false;
              err.textContent = S.memUndo[str(r.id)].msg;
              err.hidden = false;
            }
          });
        }));
        act.appendChild(btn);
      }
      ul.appendChild(h('li', { class: 'row' + (undone ? ' is-off' : '') },
        h('div', { class: 'row-main' },
          h('div', { class: 'row-title' }, h('span', { class: 'tag', text: r.opLabel }), h('span', { class: 'tag', text: r.target })),
          h('div', { class: 'row-text' + (r.op === 'remove' ? ' is-removed' : ''), text: r.text }),
          r.before ? h('div', { class: 'small muted', text: '原来：' + r.before }) : null,
          h('div', { class: 'small muted' }, h('span', { text: r.origin + ' · ' + formatTime(r.ts) }),
            r.session_id ? h('button', { class: 'linklike', type: 'button', text: '  看那个对话',
              on: { click: function () { go('#/task/' + encodeURIComponent(r.session_id)); } } }) : null),
          err),
        act));
    });
    sec.appendChild(ul);
    return sec;
  }

  // 定时
  function pageSchedule(body, alive) {
    return api('GET', apiUrl('/api/schedules', { workspace: S.wsId })).then(function (d) {
      if (!alive()) return;
      clear(body);
      var items = asList(d, 'schedules');
      var prompt = h('textarea', { rows: 3, placeholder: '例如：汇总“销售日报”文件夹里本周的日报，生成一页周报 Word，存到“周报”文件夹。', required: true });
      var when = h('input', { type: 'text', placeholder: '每周五 17:00', required: true });
      var tomorrow = new Date(Date.now() + 86400000);
      var once = tomorrow.getFullYear() + '-' + pad(tomorrow.getMonth() + 1) + '-' + pad(tomorrow.getDate()) + ' 09:00';
      var chips = h('div', { class: 'chips' });
      ['每天 09:00', '每周一 09:00', '每2小时', once].forEach(function (x) {
        chips.appendChild(h('button', { class: 'chip mono', type: 'button', text: x, on: { click: function () { when.value = x; when.focus(); } } }));
      });
      var add = section('添加定时任务', '到点时 Agent 看不到现在的对话，所以把要做的事写完整：用哪些文件、做成什么、存到哪里。');
      add.appendChild(inlineForm([field('要做的事', prompt), field('什么时候', when, '可以写：每天 09:00、每周一 09:00、每30分钟、每2小时，或者某个具体时间。'), chips], '添加', function () {
        var p = prompt.value.trim(), w = when.value.trim();
        if (!p || !w) throw new Error('要做的事和时间都要填。');
        return api('POST', '/api/schedules', { workspace_id: S.wsId, prompt: p, when: w }).then(function () {
          prompt.value = ''; when.value = '';
          return pageSchedule(body, alive);
        });
      }));
      body.appendChild(add);

      var list = section('已有的定时任务');
      if (!items.length) list.appendChild(emptyRow('还没有。'));
      else {
        var ul = h('ul', { class: 'rows' });
        items.forEach(function (s) {
          var on = !!s.enabled;
          ul.appendChild(h('li', { class: 'row' + (on ? '' : ' is-off') },
            h('div', { class: 'row-main' },
              h('div', { class: 'row-title' }, h('span', { class: 'mono', text: s.spec || s.when || '' }),
                h('span', { class: 'tag', text: on ? '启用中' : '已停用' })),
              h('div', { class: 'row-text', text: s.prompt }),
              h('div', { class: 'small muted', text: (on && s.next_run ? '下次：' + formatTime(s.next_run) : '') +
                (s.last_run ? (on && s.next_run ? '，' : '') + '上次：' + formatTime(s.last_run) : '') })),
            h('div', { class: 'row-actions' },
              h('button', { class: 'btn btn-sm', type: 'button', text: on ? '停用' : '启用',
                on: { click: function () {
                  return api('PATCH', '/api/schedules/' + encodeURIComponent(s.id), { enabled: !on }).then(function () { return pageSchedule(body, alive); });
                } } }),
              h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '删除',
                on: { click: confirmThen('删除这个定时任务？', function () {
                  return api('DELETE', '/api/schedules/' + encodeURIComponent(s.id)).then(function () { return pageSchedule(body, alive); });
                }) } }))));
        });
        list.appendChild(ul);
      }
      body.appendChild(list);
    });
  }

  // 技能
  function pageSkills(body, alive) {
    return api('GET', '/api/skills').then(function (d) {
      if (!alive()) return;
      clear(body);
      var items = normalizeSkills(d);
      var mine = items.filter(function (s) { return s.source === 'user'; }).length;
      body.appendChild(skillInstallBox(function () { return alive() ? pageSkills(body, alive) : null; }));
      body.appendChild(skillLearnBox());
      var list = section('可用的技能', '“内置”的随软件提供；“公司”的来自公司共享目录；“我的”是你同意后 Agent 存下的做法；“自己学的”是它做完事以后自己总结的；“装的”是从外面装进来的技能包。后三种在这台电脑上，可以删除。');
      if (!items.length) list.appendChild(emptyRow('没有找到技能。'));
      else {
        if (items.length > 1) list.appendChild(h('p', { class: 'muted small', text: '共 ' + items.length + ' 个' + (mine ? '，其中我的 ' + mine + ' 个。' : '。') }));
        var ul = h('ul', { class: 'rows' });
        items.forEach(function (s) { ul.appendChild(skillRow(s, function () { return alive() ? pageSkills(body, alive) : null; })); });
        list.appendChild(ul);
      }
      body.appendChild(list);
    });
  }

  /** 技能页"自己学"那一栏（版本 27，照 Hermes 的学习闭环）：做完事以后要不要自己把做法存成技能。 */
  function skillLearnBox() {
    var box = section('自己学', '一件事做了好几步、做成了，我会在后台回头看一遍：值得以后照做的，存成技能；这次照着做的技能有不对的地方，改掉。'
      + '学到的、改过的都会在那个对话里留一条提示，不认可可以当场撤掉。“内置”和“装的”技能我不会改。');
    var opts = [['auto', '自己学', '做完以后自己存、自己改，留一条能撤掉的提示'],
                ['ask', '先问我', '只提示“可以存成技能”，你点了才存'],
                ['off', '不学', '不提示，也不存']];
    var row = h('div', { class: 'chips', role: 'radiogroup', 'aria-label': '技能自己学不学' });
    var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
    var btns = {};
    function mark(cur) { opts.forEach(function (o) { btns[o[0]].setAttribute('aria-checked', o[0] === cur ? 'true' : 'false'); btns[o[0]].classList.toggle('is-on', o[0] === cur); }); }
    opts.forEach(function (o) {
      btns[o[0]] = h('button', { class: 'chip', type: 'button', role: 'radio', 'aria-checked': 'false', text: o[1], title: o[2],
        on: { click: guard(function () {
          err.hidden = true;
          return api('POST', '/api/settings', { skills: { auto_learn: o[0] } }).then(function () {
            mark(o[0]);
            toast('技能：' + o[1] + '。' + o[2] + '。', 'info');
          }, function (e) { err.textContent = (e && e.message) || '没有改成。'; err.hidden = false; });
        }) } });
      row.appendChild(btns[o[0]]);
    });
    box.appendChild(row);
    box.appendChild(err);
    api('GET', '/api/settings').then(function (conf) {
      var cur = conf && conf.skills && typeof conf.skills.auto_learn === 'string' ? conf.skills.auto_learn : 'auto';
      mark(cur === 'ask' || cur === 'off' ? cur : 'auto');
    }, function () { mark('auto'); });
    return box;
  }

  /** 技能页最上面那一栏：贴一个来源 → 列出里面的技能（带检查结果）→ 勾选 → 安装。和对话里让 Agent 装是同一套检查。 */
  function skillInstallBox(reload) {
    var box = section('找技能、装技能', '装别人写好的技能包（一个文件夹加一份 SKILL.md 的那种，Claude Code、Hermes、OpenClaw 用的都是它）。知道地址就贴地址；不知道就输几个词来找。也可以直接在对话里说“帮我找个做 PPT 的技能”“帮我装 obra/superpowers 的技能”。');
    var input = h('input', { class: 'input', type: 'text', id: 'skill-src', autocomplete: 'off', spellcheck: 'false',
      placeholder: 'GitHub 仓库（owner/repo）、网址、这台电脑上的文件夹；或者输几个词来找，例如 excel', 'aria-label': '技能的来源，或者搜索词' });
    var btn = h('button', { class: 'btn', type: 'button', text: '看看有哪些' });
    var out = h('div', { class: 'skill-install-out', 'aria-live': 'polite' });
    box.appendChild(h('div', { class: 'skill-install-bar' }, input, btn));
    box.appendChild(out);
    var busy = false;

    function fail(e) { clear(out); out.appendChild(h('p', { class: 'form-error', role: 'alert', text: (e && e.message) || '没有成功。' })); }

    function show(d, source) {
      clear(out);
      var items = (skillInstallOf({ kind: 'skill_install', items: d && d.skills }) || { items: [] }).items;
      if (!items.length) { out.appendChild(emptyRow('里面没有找到技能。')); return; }
      out.appendChild(h('p', { class: 'muted small', text: str(d.source) + ' 里有 ' + items.length + ' 个技能。勾上要装的：' }));
      var picks = Array.isArray(d.picks) ? d.picks.map(str) : [];
      var boxes = [];
      var ul = h('ul', { class: 'skill-pick' });
      items.forEach(function (x) {
        var same = x.stateText === '已经装了这一份';
        var cb = h('input', { type: 'checkbox', disabled: !x.installable, 'aria-label': '安装 ' + x.name });
        cb.checked = x.installable && !same && (picks.length ? picks.indexOf(x.name) >= 0 : false);
        boxes.push({ cb: cb, name: x.name });
        var li = h('li', { class: 'skill-pick-row' + (x.installable ? '' : ' is-off') },
          h('label', { class: 'skill-pick-head' }, cb, h('span', { class: 'mono', text: x.name }),
            !x.installable ? h('span', { class: 'tag tag-bad', text: '不能装' }) : x.verdict === 'warn' ? h('span', { class: 'tag tag-warn', text: '留意' }) : null,
            x.stateText ? h('span', { class: 'muted small', text: x.stateText }) : null),
          x.description ? h('div', { class: 'row-text', text: x.description }) : null);
        x.findings.forEach(function (f) {
          li.appendChild(h('div', { class: 'skill-find is-' + f.level, text: (f.level === 'block' ? '检查没过：' : f.level === 'warn' ? '留意：' : '') + f.text }));
        });
        ul.appendChild(li);
      });
      out.appendChild(ul);
      var go2 = h('button', { class: 'btn btn-primary', type: 'button', text: '安装选中的' });
      var all = h('button', { class: 'btn btn-ghost', type: 'button', text: '全选' });
      all.addEventListener('click', function () { boxes.forEach(function (b) { if (!b.cb.disabled) b.cb.checked = true; }); });
      go2.addEventListener('click', guard(function () {
        var names = boxes.filter(function (b) { return b.cb.checked; }).map(function (b) { return b.name; });
        if (!names.length) { toast('先勾上要装的技能。', 'info'); return; }
        go2.disabled = true;
        return api('POST', '/api/skills/install', { source: source, names: names }).then(function (r) {
          var done = (r && Array.isArray(r.installed)) ? r.installed : [];
          var skipped = (r && Array.isArray(r.skipped)) ? r.skipped : [];
          toast(done.length ? '装上了 ' + done.length + ' 个技能：' + done.join('、') + (skipped.length ? '；' + skipped.length + ' 个没装' : '')
                            : '一个也没装上：' + skipped.map(function (x) { return str(x.name) + '（' + str(x.reason) + '）'; }).join('；'), done.length ? 'info' : 'error');
          return reload();
        }, function (e) { go2.disabled = false; fail(e); });
      }));
      out.appendChild(h('div', { class: 'skill-install-actions' }, go2, all));
    }

    // 输的不是来源、是几个词：列出找到的技能和仓库，点"看看"再取回来检查
    function showFound(r) {
      clear(out);
      if (!r.found.length && !r.repos.length) {
        out.appendChild(emptyRow('按「' + r.query + '」没有找到技能。换几个英文关键词试试，例如 excel、powerpoint、meeting notes。'));
        r.notes.forEach(function (n) { out.appendChild(h('p', { class: 'muted small', text: n })); });
        return;
      }
      out.appendChild(h('p', { class: 'muted small', text: '按「' + r.query + '」找到这些。点“看看”把它取回来检查，再决定装不装。装的次数多、星数高不等于安全。' }));
      var ul = h('ul', { class: 'skill-pick' });
      function row(title, sub, text, source, pick) {
        var look = h('button', { class: 'btn btn-sm', type: 'button', text: '看看', 'aria-label': '看看 ' + title });
        look.addEventListener('click', guard(function () { input.value = source; return inspect(pick ? [pick] : null); }));
        ul.appendChild(h('li', { class: 'skill-pick-row skill-found-row' },
          h('div', { class: 'skill-pick-head' }, h('span', { class: 'mono', text: title }), sub ? h('span', { class: 'muted small', text: sub }) : null, look),
          text ? h('div', { class: 'row-text', text: text }) : null));
      }
      r.found.forEach(function (x) {
        row(x.name, x.source + ' · 装过 ' + countText(x.installs) + (x.installs >= 10000 ? '次' : ' 次') + (x.installed ? ' · 你已经装了' : ''), '', x.source, x.name);
      });
      r.repos.forEach(function (x) { row(x.repo, x.meta, x.description, x.repo, ''); });
      out.appendChild(ul);
      r.notes.forEach(function (n) { out.appendChild(h('p', { class: 'muted small', text: n })); });
    }

    function inspect(picks) {
      var source = str(input.value).trim();
      if (!source || busy) return;
      busy = true;
      btn.disabled = true;
      clear(out);
      out.appendChild(h('p', { class: 'muted small', text: '正在取回来检查…' }));
      return api('POST', '/api/skills/inspect', { source: source }).then(function (d) {
        var found = skillSearchOf(d);
        if (found) { showFound(found); return; }
        if (Array.isArray(picks) && picks.length && d && !(Array.isArray(d.picks) && d.picks.length)) d.picks = picks;
        show(d, source);
      }, fail).then(function () { busy = false; btn.disabled = false; });
    }
    btn.addEventListener('click', guard(function () { return inspect(); }));
    input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); inspect(); } });
    if (S.skillSrc) {                      // 从 /装技能 过来的：来源已经给了，直接看
      input.value = S.skillSrc;
      S.skillSrc = '';
      inspect();
    }
    return box;
  }

  /** 技能那一行的小标签：内置 / 公司 / 装的 / 自己学的 / 我的。 */
  function skillKind(s) {
    s = s || {};
    if (s.source !== 'user') return s.source === 'shared' ? '公司' : '内置';
    return s.origin ? '装的' : s.learned ? '自己学的' : '我的';
  }

  /** 技能那一行的用量："用过 3 次 · 上次 11-30"；没用过、不是本机的技能时是空的。 */
  function skillUsageText(s, nowMs) {
    s = s || {};
    if (s.source !== 'user' || !(s.useCount > 0)) return s.source === 'user' && s.learned ? '还没用过' : '';
    return '用过 ' + s.useCount + ' 次' + (s.lastUsed ? ' · 上次 ' + shortDate(s.lastUsed, nowMs) : '');
  }

  function skillRow(s, reload) {
    var user = s.source === 'user';
    var open = false, loaded = false, loading = false;
    var bodyBox = h('div', { class: 'skill-body', hidden: true });
    var bodyId = 'skill-body-' + s.name.replace(/[^a-z0-9-]/gi, '_');
    bodyBox.id = bodyId;
    var toggle = h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '看正文', 'aria-expanded': 'false', 'aria-controls': bodyId,
      'aria-label': '看「' + s.name + '」的正文' });

    function setOpen(v) {
      open = v;
      bodyBox.hidden = !v;
      toggle.textContent = v ? '收起' : '看正文';
      toggle.setAttribute('aria-expanded', v ? 'true' : 'false');
    }
    toggle.addEventListener('click', guard(function () {
      if (open) { setOpen(false); return; }
      setOpen(true);
      if (loaded || loading) return;
      loading = true;
      clear(bodyBox);
      bodyBox.appendChild(h('p', { class: 'muted small', text: '正在读取…' }));
      return api('GET', '/api/skills/' + encodeURIComponent(s.name)).then(function (d) {
        loading = false;
        loaded = true;
        clear(bodyBox);
        var text = d && typeof d === 'object' ? str(d.body) : '';
        // 版本 27：合不合 Agent Skills 开放规范（agentskills.io）；有上一份时能改回去
        var spec = d && d.spec && typeof d.spec === 'object' ? d.spec : null;
        if (spec) {
          bodyBox.appendChild(h('p', { class: 'muted small skill-spec', text: spec.ok
            ? '格式符合 Agent Skills 开放规范（agentskills.io），可以直接拿到别的 Agent 里用。'
            : '和 Agent Skills 开放规范（agentskills.io）不一致的地方：' + (spec.problems || []).join('；') + '。在这里能用，拿到别处可能不认。' }));
        }
        if (d && d.has_backup) {
          bodyBox.appendChild(h('p', { class: 'small' }, h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '改回上一份',
            title: '这个技能被改过。点这里换回改之前的那份；再点一次又换回来',
            on: { click: guard(function () {
              return api('POST', '/api/skills/' + encodeURIComponent(s.name) + '/revert').then(function () {
                toast('技能「' + s.name + '」换回上一份了。', 'info');
                return reload();
              });
            }) } })));
        }
        if (!text.trim()) { bodyBox.appendChild(h('p', { class: 'muted small', text: '这个技能没有正文。' })); return; }
        bodyBox.appendChild(setMarkdown(h('div', { class: 'md' }), text));
      }, function (e) {
        loading = false;
        clear(bodyBox);
        bodyBox.appendChild(h('p', { class: 'form-error', role: 'alert', text: (e && e.message) || '没有读到正文。' }));
      });
    }));

    var actions = h('div', { class: 'row-actions' }, toggle);
    if (user && s.learned) {
      // 自己学的技能很久不用会被归档；钉住的不会
      actions.appendChild(h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: s.pinned ? '取消钉住' : '钉住',
        title: s.pinned ? '取消以后，很久不用它会被收进归档' : '自己学的技能 120 天不用会被收进归档（不删）。钉住的不会',
        on: { click: guard(function () {
          return api('POST', '/api/skills/' + encodeURIComponent(s.name) + '/pin', { pinned: !s.pinned }).then(reload);
        }) } }));
    }
    if (user) {
      actions.appendChild(h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删除',
        'aria-label': '删除技能「' + s.name + '」',
        on: { click: confirmThen('删除技能「' + s.name + '」？删除后我不会再照这个做法做事。', function () {
          return api('DELETE', '/api/skills/' + encodeURIComponent(s.name)).then(function () {
            toast('技能「' + s.name + '」已删除。', 'info');
            return reload();
          });
        }) } }));
    }
    return h('li', { class: 'row skill-row' },
      h('div', { class: 'row-main' },
        h('div', { class: 'row-title' }, h('span', { class: 'mono', text: s.name }),
          h('span', { class: 'tag' + (user ? ' tag-mine' : ''), text: skillKind(s) }),
          s.pinned ? h('span', { class: 'tag', text: '钉住' }) : null,
          s.stale ? h('span', { class: 'tag', title: '很久没用了。再过一阵会被收进归档（不删）；用一次或者钉住就不会', text: '很久没用' }) : null,
          s.origin ? h('span', { class: 'muted small', text: '来自 ' + s.origin }) : null,
          skillUsageText(s) ? h('span', { class: 'muted small', text: skillUsageText(s) }) : null),
        h('div', { class: 'row-text', text: clip(s.description, 300) || '' }),
        bodyBox),
      actions);
  }

  // 设置
  var SETTING_TEXT = { 'default': '按批准方式', allow: '直接做', allow_inside: '工作区内直接读', ask: '先问我', deny: '不许用' };

  // ---------------- 设置页分层（版本 24） ----------------
  // 用户说"设置界面太不简洁明了了：应该是一层一层的进去，不要所有的都塞在一起"。
  // 首页只列这几类（每行带现在的值）；点进去是这一类的几节，上面有返回。地址 #/settings、#/settings/<类>。
  function settingsGroups() {
    return [
    { id: 'appearance', title: '外观', desc: '主题、背景照片' },
    { id: 'model', title: '模型', desc: '用哪个模型，添加别的模型' },
    { id: 'approval', title: '批准和安全', desc: '动手之前要不要先问你，操作记录' },
    { id: 'chat', title: '对话', desc: '对我的要求、通知、所在地' },
    { id: 'web', title: '联网和网页', desc: '联网搜索，操作网页' },
    { id: 'folder', title: '文件夹', desc: '这个文件夹的说明和网络设置' },
    { id: 'voice', title: '语音', desc: '语音输入用的识别服务' },
    { id: 'channels', title: '多端', desc: '在聊天软件里用：Telegram、飞书、钉钉' },
    { id: 'shared', title: '公司共享目录', desc: '公司统一下发的设置、技能和资料' },
    { id: 'advanced', title: '高级', desc: '语义检索、执行内核、钩子，一般不用动' }
    ];
  }

  /** 设置首页每一行右边显示的"现在是什么"。conf 是设置，extra 是界面这边才知道的（主题名、内核名）。只说确定的，没有就留空。 */
  function settingsSummary(conf, extra) {
    conf = conf && typeof conf === 'object' ? conf : {};
    extra = extra || {};
    var out = {};
    var bg = bgState(conf.ui && conf.ui.background);
    out.appearance = [str(extra.theme), bg.image ? '有背景照片' : ''].filter(Boolean).join(' · ');
    var eps = (Array.isArray(conf.endpoints) ? conf.endpoints : []).filter(function (e) { return e && typeof e === 'object'; });
    out.model = eps.length ? (str(eps[0].model) || str(eps[0].name)) + (eps.length > 1 ? ' 等 ' + eps.length + ' 个' : '') : '还没配置';
    out.approval = { manual: '每步都问', auto: '自动', full: '全放行' }[conf.approval_mode] || '';
    out.chat = str(conf.instructions).trim() ? '写了对我的要求' : '';
    var web = conf.web && typeof conf.web === 'object' ? conf.web : null;
    var br = conf.browser && typeof conf.browser === 'object' ? conf.browser : null;
    out.web = [web ? '联网' + (web.enabled ? '开' : '关') : '', br ? '操作网页' + (br.enabled === false ? '关' : '开') : ''].filter(Boolean).join(' · ');
    out.folder = '';
    out.voice = conf.asr && str(conf.asr.base_url).trim() ? '已配置' : '没配置';
    out.channels = channelsSummary(conf.gateway);
    out.shared = conf.shared && str(conf.shared.path).trim() ? '已设置' : '没设置';
    out.advanced = extra.kernel === 'langgraph' ? 'LangGraph 内核' : '';
    return out;
  }

  /** 设置首页"多端"那一行右边的字：没开 / 开着的平台。 */
  function channelsSummary(gw) {
    gw = gw && typeof gw === 'object' ? gw : null;
    if (!gw) return '';
    if (!gw.enabled) return '没开';
    var names = { telegram: 'Telegram', feishu: '飞书', dingtalk: '钉钉' };
    var on = Object.keys(gw.platforms || {}).filter(function (k) { return gw.platforms[k] && gw.platforms[k].enabled; })
      .map(function (k) { return names[k] || k; });
    return on.length ? on.join('、') : '开着，还没选平台';
  }

  /** 一个平台现在的情况 → 一句话和颜色。 */
  function channelState(p) {
    p = p || {};
    if (!p.enabled) return { text: '没开', tone: '' };
    if (!p.configured) return { text: '还没填好', tone: 'warn' };
    if (p.state === 'connected') return { text: '已连接' + (p.detail ? '（' + p.detail + '）' : ''), tone: 'ok' };
    if (p.state === 'error') return { text: '连不上：' + (p.error || '原因不明'), tone: 'bad' };
    if (p.state === 'connecting') return { text: '正在连…', tone: '' };
    return { text: '总开关关着，没有去连', tone: '' };
  }

  /** 设置 → 多端（版本 28，照 Hermes 的 messaging gateway）：总开关、每个平台一张卡片、配对。 */
  function channelsSection() {
    var sec = section('在聊天软件里用', '把这个助手接到聊天软件上，不在电脑前也能让它做事、问它进展；要你同意的步骤它会在聊天里问。'
      + '电脑要开着、这个程序要在运行。只收发文字，做出来的文件留在电脑上。默认谁都用不了：要么把编号写进白名单，要么用配对码批准。');
    sec.id = 'settings-channels';
    var box = h('div', { class: 'ch-box' }, h('p', { class: 'muted small', text: '正在读取…' }));
    sec.appendChild(box);

    function load() {
      return api('GET', '/api/gateway').then(draw, function (e) {
        clear(box);
        box.appendChild(h('p', { class: 'mem-hint', text: capsFromError(e) === 'missing' || (e && e.status === 404)
          ? '现在运行的程序还没有这个功能。关掉程序，重新运行启动脚本后再来。' : ((e && e.message) || '没有读到。') }));
      });
    }

    function save(patch, okWord) {
      return api('POST', '/api/settings', { gateway: patch }).then(function () {
        if (okWord) toast(okWord, 'info');
        return new Promise(function (res) { setTimeout(res, 900); }).then(load);     // 等它重新连一下再看状态
      });
    }

    function draw(d) {
      clear(box);
      d = d && typeof d === 'object' ? d : {};
      var on = h('input', { type: 'checkbox', checked: !!d.enabled });
      on.addEventListener('change', guard(function () {
        var want = on.checked;
        return save({ enabled: want }, want ? '多端接入已打开。' : '多端接入已关闭，聊天软件里发的话不会再有回应。');
      }));
      box.appendChild(h('label', { class: 'check' }, on, h('span', { text: '打开多端接入' })));
      (Array.isArray(d.platforms) ? d.platforms : []).forEach(function (p) { box.appendChild(platformCard(p, d.enabled)); });
      box.appendChild(pairingBox(d));
    }

    function platformCard(p, gwOn) {
      var st = channelState(p);
      var card = h('div', { class: 'ch-card' });
      var en = h('input', { type: 'checkbox', checked: !!p.enabled });
      card.appendChild(h('div', { class: 'ch-head' },
        h('label', { class: 'check' }, en, h('span', { class: 'ch-name', text: str(p.label) })),
        h('span', { class: 'ch-state' + (st.tone ? ' is-' + st.tone : ''), text: p.enabled && !gwOn ? '总开关关着' : st.text })));
      var inputs = {};
      (p.fields || []).forEach(function (f) {
        var inp = h('input', { type: f.secret ? 'password' : 'text', class: 'mono', value: str(f.value), autocomplete: 'off', spellcheck: 'false',
          placeholder: f.required ? '' : '可不填' });
        inputs[f.key] = { el: inp, orig: str(f.value) };
        card.appendChild(field(str(f.label), inp, str(f.hint)));
      });
      var allow = h('input', { type: 'text', class: 'mono', value: (p.allowed_users || []).join(', '), placeholder: '可不填。多个用逗号隔开' });
      card.appendChild(field('白名单', allow, '这些编号的人不用配对就能用（对方在聊天里发一句话，拿到配对码的同时你也能在下面看到他的编号）。不填就全靠配对码。'));
      var out = h('p', { class: 'small ch-out', role: 'status' });
      function patch() {
        var one = { enabled: en.checked, allowed_users: allow.value.split(/[,，\s]+/).map(function (x) { return x.trim(); }).filter(Boolean) };
        Object.keys(inputs).forEach(function (k) { if (inputs[k].el.value !== inputs[k].orig) one[k] = inputs[k].el.value.trim(); });
        var o = { platforms: {} };
        o.platforms[p.platform] = one;
        return o;
      }
      card.appendChild(h('div', { class: 'row-actions' },
        h('button', { class: 'btn btn-sm btn-primary', type: 'button', text: '保存', on: { click: guard(function () {
          return save(patch(), str(p.label) + '的设置存好了。');
        }) } }),
        h('button', { class: 'btn btn-sm', type: 'button', text: '测试连接', title: '先保存，再用存好的凭据试连一下（不收发消息）',
          on: { click: guard(function () {
            out.className = 'small ch-out';
            out.textContent = '正在试…';
            return api('POST', '/api/settings', { gateway: patch() }).then(function () {
              return api('POST', '/api/gateway/test', { platform: p.platform });
            }).then(function (r) {
              out.textContent = (r && r.detail) || (r && r.ok ? '能连上。' : '连不上。');
              out.className = 'small ch-out ' + (r && r.ok ? 'is-ok' : 'is-bad');
            }, function (e) { out.textContent = (e && e.message) || '没有试成。'; out.className = 'small ch-out is-bad'; });
          }) } })));
      card.appendChild(out);
      return card;
    }

    function pairingBox(d) {
      var wrap = h('div', { class: 'ch-card ch-pair' }, h('div', { class: 'ch-head' }, h('span', { class: 'ch-name', text: '配对' })));
      wrap.appendChild(h('p', { class: 'panel-desc', text: '不在白名单里的人在聊天里给它发一句话，会拿到一个 8 位的配对码（1 小时内有效）。让他把码告诉你，在这里输入，他就能用了。'
        + '群里不认识的人发的话它不理。' }));
      var names = {};
      (d.platforms || []).forEach(function (p) { names[p.platform] = str(p.label); });
      var sel = h('select', { 'aria-label': '平台' });
      (d.platforms || []).forEach(function (p) { sel.appendChild(h('option', { value: p.platform, text: str(p.label) })); });
      var code = h('input', { type: 'text', class: 'mono', maxlength: 12, placeholder: '8 位配对码', autocomplete: 'off', spellcheck: 'false', 'aria-label': '配对码' });
      var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
      var pend = Array.isArray(d.pending) ? d.pending : [];
      if (pend.length) {
        if (pend[0].platform) sel.value = pend[0].platform;
        var ul = h('ul', { class: 'rows' });
        pend.forEach(function (x) {
          ul.appendChild(h('li', { class: 'row' }, h('div', { class: 'row-main' },
            h('div', { class: 'row-title' }, h('span', { text: (names[x.platform] || x.platform) + ' · ' + (str(x.user_name) || '（没有名字）') }),
              h('span', { class: 'muted small mono', text: '编号 ' + str(x.user_id) })),
            h('div', { class: 'row-text muted small', text: '等你输入他拿到的配对码' }))));
        });
        wrap.appendChild(h('p', { class: 'small', text: '等着批准的：' }));
        wrap.appendChild(ul);
      }
      wrap.appendChild(h('div', { class: 'ch-pair-form' }, sel, code,
        h('button', { class: 'btn btn-sm btn-primary', type: 'button', text: '批准', on: { click: guard(function () {
          err.hidden = true;
          if (!code.value.trim()) { code.focus(); return; }
          return api('POST', '/api/gateway/pairing/approve', { platform: sel.value, code: code.value.trim() }).then(function (r) {
            toast('批准了：' + (str(r && r.user_name) || str(r && r.user_id)) + '。他现在可以直接用了。', 'info');
            return load();
          }, function (e) { err.textContent = (e && e.message) || '没有批准成。'; err.hidden = false; });
        }) } })));
      wrap.appendChild(err);
      var ok = Array.isArray(d.approved) ? d.approved : [];
      if (ok.length) {
        var ul2 = h('ul', { class: 'rows' });
        ok.forEach(function (x) {
          ul2.appendChild(h('li', { class: 'row' }, h('div', { class: 'row-main' },
            h('div', { class: 'row-title' }, h('span', { text: (names[x.platform] || x.platform) + ' · ' + (str(x.user_name) || '（没有名字）') }),
              h('span', { class: 'muted small mono', text: '编号 ' + str(x.user_id) }))),
            h('div', { class: 'row-actions' }, h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '取消',
              on: { click: confirmThen('取消「' + (str(x.user_name) || str(x.user_id)) + '」？取消后他发的话它不再理。', function () {
                return api('POST', '/api/gateway/pairing/revoke', { platform: x.platform, user_id: str(x.user_id) }).then(load);
              }) } }))));
        });
        wrap.appendChild(h('p', { class: 'small', text: '已经批准的：' }));
        wrap.appendChild(ul2);
      }
      return wrap;
    }

    load();
    return sec;
  }

  function themeLabel() {
    var T = themeApi();
    if (!T) return '';
    var pref = '';
    try { pref = str(T.pref()); } catch (e) { pref = ''; }
    if (!pref || pref === 'auto') return '跟随系统';
    var hit = (T.list || []).filter(function (t) { return t.id === pref; })[0];
    return hit ? str(hit.name) : '';
  }

  /** 把设置页搭成两层：首页（类的列表）和某一类的页面，两层之间滑动切换。
   *  groups：{ 类: [这一类的几节（已经建好的元素）] }；sums：settingsSummary 的结果；start：一进来就要看的那一类（空串 = 首页）。
   *  返回 nav(类)：路由发现地址变了时调它（不重画，只换层）。进下一层从右边滑进来，返回从左边滑进来；系统设了"减少动效"就直接换。 */
  function settingsShell(body, groups, sums, start) {
    var metas = settingsGroups().filter(function (g) { return groups[g.id] && groups[g.id].length; });
    var list = h('ul', { class: 'set-list' });
    var marks = { appearance: 'monitor', model: 'spark', approval: 'lock', chat: 'chat', web: 'globe',
      folder: 'folder', voice: 'mic', channels: 'command', shared: 'book', advanced: 'settings' };
    metas.forEach(function (g) {
      list.appendChild(h('li', {}, h('button', { class: 'set-row', type: 'button', 'data-id': g.id,
        on: { click: function () { go('#/settings/' + g.id); } } },
        h('span', { class: 'set-icon', 'aria-hidden': 'true' }, icon(marks[g.id] || 'settings', 19)),
        h('span', { class: 'set-row-main' }, h('span', { class: 'set-row-title', text: g.title }), h('span', { class: 'set-row-desc', text: g.desc })),
        sums && sums[g.id] ? h('span', { class: 'set-row-val', text: sums[g.id] }) : null,
        h('span', { class: 'set-row-go', 'aria-hidden': 'true' }))));
    });
    var root = h('div', { class: 'set-pane set-root' }, list);
    var title = h('h2', { class: 'set-title' });
    var dbody = h('div', { class: 'set-body' });
    var back = h('button', { class: 'set-back', type: 'button', 'aria-label': '返回设置', on: { click: function () { go('#/settings'); } } },
      h('span', { class: 'set-back-arrow', 'aria-hidden': 'true' }), h('span', { text: '设置' }));
    var detail = h('div', { class: 'set-pane set-detail', hidden: true }, h('div', { class: 'set-head' }, back, title), dbody);
    var shell = h('div', { class: 'set-shell' }, root, detail);
    body.appendChild(shell);
    var cur = null, rootScroll = 0, timers = [];
    var ANIM = ['set-enter', 'set-leave'];

    function scroller() { return $('view-page'); }
    /** 换层（版本 25，照用户 NW 项目的 page-slide）：先让旧的一层很快淡出（80 毫秒），再让新的一层淡入并上移 4 像素（240 毫秒）。
     *  不是横向平移——上一版我把"框之间的滑动"理解成两层横着推，其实他说的是选中框的滑动（slideBox）。then：旧的一层走完后做的事（换内容、滚到顶）。 */
    function swap(inPane, outPane, animate, then) {
      timers.forEach(clearTimeout); timers = [];
      [root, detail].forEach(function (p) { ANIM.forEach(function (c) { p.classList.remove(c); }); });
      function enter() {
        if (outPane !== inPane) outPane.hidden = true;
        ANIM.forEach(function (c) { outPane.classList.remove(c); });
        if (then) then();
        inPane.hidden = false;
        if (!animate || reducedMotion()) return;
        void inPane.offsetWidth;                                                  // 让浏览器先算一遍，动画才从头开始
        inPane.classList.add('set-enter');
        timers.push(setTimeout(function () { inPane.classList.remove('set-enter'); }, 280));
      }
      if (!animate || reducedMotion() || outPane.hidden) { enter(); return; }
      outPane.classList.add('set-leave');
      timers.push(setTimeout(enter, 80));
    }
    function nav(id, animate) {
      var g = metas.filter(function (x) { return x.id === id; })[0];
      var to = g ? g.id : '';
      if (to === cur) return;
      var sc = scroller(), from = cur;
      if (to) {
        if (from === '' && sc) rootScroll = sc.scrollTop;
        swap(detail, from ? detail : root, animate, function () {
          clear(dbody);
          groups[to].forEach(function (el) { dbody.appendChild(el); });
          if (to === 'approval') syncApprovalPanel();
          setText(title, g.title);
          if (sc) sc.scrollTop = 0;
        });
      } else {
        swap(root, detail, animate, function () {
          if (sc) sc.scrollTop = rootScroll;
          var row = from ? list.querySelector('[data-id="' + from + '"]') : null;
          if (row && animate && row.focus) { try { row.focus({ preventScroll: true }); } catch (e) { /* 老浏览器 */ } }
        });
      }
      shell.setAttribute('data-level', to ? 'detail' : 'root');
      cur = to;
    }
    nav(start, false);
    return function (id) { nav(str(id), true); };
  }

  // ---------------- 背景照片（版本 24） ----------------
  /** 设置里的 ui.background 整理成 { image, veil }：文件名不合规当作没有，遮罩夹在 0.6–0.95 之间。 */
  function bgState(g) {
    g = g && typeof g === 'object' ? g : {};
    var image = /^bg-\d{8}-\d{6}\.(jpg|png|webp)$/.test(str(g.image)) ? str(g.image) : '';
    var v = typeof g.veil === 'number' && isFinite(g.veil) ? g.veil : 0.82;
    return { image: image, veil: Math.min(0.95, Math.max(0.6, v)) };
  }

  /** 照片缩到多大：最长边不超过 max，等比例；本来就小的不放大。 */
  function fitSize(w, hh, max) {
    w = Math.max(1, Math.round(w)); hh = Math.max(1, Math.round(hh));
    var k = Math.min(1, max / Math.max(w, hh));
    return { w: Math.max(1, Math.round(w * k)), h: Math.max(1, Math.round(hh * k)) };
  }

  /** 把背景铺上或撤掉：body 上加 has-bg，照片的地址和遮罩放进两个 CSS 变量，样式在 app.css 末尾。 */
  function applyBackground(g) {
    var st = bgState(g), b = document.body;
    if (!b || !b.style) return st;
    if (st.image) {
      b.style.setProperty('--user-bg', 'url("/api/ui/background?t=' + encodeURIComponent(str(S.token)) + '&v=' + encodeURIComponent(st.image) + '")');
      b.style.setProperty('--bg-veil', String(st.veil));
      b.classList.add('has-bg');
    } else {
      b.classList.remove('has-bg');
      b.style.removeProperty('--user-bg');
    }
    return st;
  }

  /** 在浏览器里把照片缩小、转成 JPEG 再上传：几 MB 的手机照片变成几百 KB，照片里带的拍摄地点等信息也不会跟着存下来。 */
  function shrinkImage(file) {
    return new Promise(function (resolve, reject) {
      if (!file || !/^image\//.test(str(file.type))) { reject(new Error('请选一张图片。')); return; }
      var url = URL.createObjectURL(file), img = new Image();
      img.onload = function () {
        try {
          var sz = fitSize(img.naturalWidth, img.naturalHeight, 2560);
          var c = document.createElement('canvas');
          c.width = sz.w; c.height = sz.h;
          c.getContext('2d').drawImage(img, 0, 0, sz.w, sz.h);
          resolve(c.toDataURL('image/jpeg', 0.86));
        } catch (e) { reject(new Error('这张图片处理不了，换一张试试。')); }
        URL.revokeObjectURL(url);
      };
      img.onerror = function () { URL.revokeObjectURL(url); reject(new Error('这种格式浏览器打不开。换成 JPG 或 PNG 再试（iPhone 的 HEIC 照片要先导出成 JPG）。')); };
      img.src = url;
    });
  }

  /** 设置 → 外观 → 背景照片：添加、换一张、去掉，调遮罩。改了立刻看到。 */
  function backgroundSection(ui) {
    var st = bgState(ui && ui.background);
    var sec = section('背景照片', '用自己的照片当背景。照片只存在这台电脑上，不会发给模型。');
    var prev = h('div', { class: 'bg-preview' });
    var file = h('input', { type: 'file', accept: 'image/*', class: 'sr-only', 'aria-label': '选一张照片' });
    var addBtn = h('button', { class: 'btn btn-primary', type: 'button' });
    var delBtn = h('button', { class: 'btn btn-ghost', type: 'button', text: '去掉照片' });
    var range = h('input', { type: 'range', min: '60', max: '95', step: '1', value: String(Math.round(st.veil * 100)), 'aria-label': '遮罩' });
    var rangeVal = h('span', { class: 'mono small muted' });
    var veilRow = h('label', { class: 'field bg-veil' }, h('span', { class: 'field-label', text: '遮罩' }),
      h('span', { class: 'bg-veil-ctl' }, range, rangeVal),
      h('span', { class: 'field-help', text: '照片上盖一层主题的底色。往右字更清楚，往左照片更明显。' }));
    function draw() {
      addBtn.textContent = st.image ? '换一张' : '添加照片';
      show(delBtn, !!st.image);
      show(veilRow, !!st.image);
      prev.classList.toggle('is-empty', !st.image);
      prev.style.backgroundImage = st.image ? 'url("/api/ui/background?t=' + encodeURIComponent(str(S.token)) + '&v=' + encodeURIComponent(st.image) + '")' : '';
      setText(rangeVal, Math.round(st.veil * 100) + '%');
      clear(prev);
      if (!st.image) prev.appendChild(h('span', { class: 'muted small', text: '还没有背景照片' }));
    }
    addBtn.addEventListener('click', function () { file.click(); });
    file.addEventListener('change', guard(function () {
      var f = file.files && file.files[0];
      file.value = '';
      if (!f) return;
      addBtn.disabled = true;
      return shrinkImage(f).then(function (data) { return api('POST', '/api/ui/background', { data: data }); }).then(function (r) {
        addBtn.disabled = false;
        st = applyBackground(r);
        draw();
        toast('背景换好了。', 'info');
      }, function (e) { addBtn.disabled = false; throw e; });
    }));
    delBtn.addEventListener('click', guard(function () {
      return api('DELETE', '/api/ui/background').then(function (r) { st = applyBackground(r); draw(); toast('背景照片去掉了。', 'info'); });
    }));
    range.addEventListener('input', function () {
      st = { image: st.image, veil: Number(range.value) / 100 };
      applyBackground(st);
      setText(rangeVal, Math.round(st.veil * 100) + '%');
    });
    range.addEventListener('change', guard(function () {
      return api('POST', '/api/settings', { ui: { background: { veil: Number(range.value) / 100 } } });
    }));
    draw();
    sec.appendChild(prev);
    sec.appendChild(h('div', { class: 'form-actions' }, addBtn, delBtn, file));
    sec.appendChild(veilRow);
    return sec;
  }

  function pageSettings(body, alive, arg) {
    var capsP = loadCaps().then(null, function () { return S.caps; });
    var tplP = api('GET', '/api/templates').then(function (x) { return Array.isArray(x) ? x : []; }, function () { return []; });
    return Promise.all([api('GET', '/api/settings'), capsP, tplP, loadShared(true)]).then(function (res) {
      var d = res[0];
      if (!alive()) return;
      clear(body);
      d = d || {};
      var conf = d.config || {};
      var tools = Array.isArray(d.tools) ? d.tools : [];
      // 第 5.3 节：被公司锁住的设置项（老后端没有 locked，什么都不锁）
      var locked = strList(d.locked);
      var tplAll = res[2] || [];
      // 版本 24：设置页分层。各节照旧建，但不再一股脑塞进页面：按类收起来，首页只列类，点进去才看到那一类的几节
      var groups = {};
      function put(id, el, first) { if (!el) return; var g = groups[id] = groups[id] || []; if (first) g.unshift(el); else g.push(el); }

      // 1. 模型
      var eps = (Array.isArray(conf.endpoints) ? conf.endpoints : []).map(function (e) {
        return { name: str(e.name), base_url: str(e.base_url), model: str(e.model), api_key: str(e.api_key), internal: e.internal !== false,
          context_window: e.context_window ? String(e.context_window) : '', max_output: e.max_output ? String(e.max_output) : '',
          max_images: e.max_images ? String(e.max_images) : '', context_from_name: e.context_from_name,
          image_tokens: e.image_tokens ? String(e.image_tokens) : '', thinking_request: e.thinking_request || 'auto',
          vision: e.caps && e.caps.vision === true ? 'yes' : e.caps && e.caps.vision === false ? 'no' : 'auto',
          _orig: e, _models: [], _note: '' };
      });
      var insideHosts = strList(conf.privacy && conf.privacy.inside_hosts);
      // 0. 外观：第一组
      put('appearance', themeSection());
      put('appearance', backgroundSection(conf.ui));
      // 我的模板（新后端的模板带 source 时才有）
      if (tplAll.some(function (t) { return t && t.source; })) put('chat', myTemplatesSection(tplAll));
var model = section('模型', '用哪个模型。可以添加多个：排在最前面的优先用，它连不上或者做不了（比如看图）时自动换后面的。对话里打 /模型 也能换。');
      model.id = 'settings-model';
      // 版本 25：用户看着这一页说"也要有可以添加别的模型的选项啊"——原来的"添加模型服务"是一行不起眼的字。
      // 现在标题右边一个显眼的"添加模型"，列表末尾一张虚线卡片，点了都是出下面这张表：先选一家，地址自动填好
      var addBox = h('div', { class: 'ep-add', hidden: true });
      var addTop = h('button', { class: 'btn btn-primary btn-sm', type: 'button', text: '添加模型', on: { click: function () { openAdd(); } } });
      var mt = model.querySelector('.panel-title');
      if (mt) { var mh = h('div', { class: 'panel-head' }); model.insertBefore(mh, mt); mh.appendChild(mt); mh.appendChild(addTop); }
      model.appendChild(addBox);
      function openAdd() {
        var presets = modelPresets(), cur = presets[0];
        var f = { name: '', base_url: cur.base_url, api_key: '', model: '' }, models = [];
        clear(addBox);
        addBox.hidden = false;
        var chips = h('div', { class: 'ep-presets', role: 'radiogroup', 'aria-label': '哪一家' });
        var fields = h('div', { class: 'ep-add-fields' });
        var warn = h('p', { class: 'ep-add-warn', role: 'note', hidden: true });
        var hint = h('p', { class: 'small muted ep-add-hint' });
        var note = h('span', { class: 'small muted ep-note' });
        function inp(key, ph, cls, type, extra) {
          return h('input', Object.assign({ type: type || 'text', class: cls || '', value: f[key], placeholder: ph, 'aria-label': ph,
            on: { input: function (ev) { f[key] = ev.target.value; if (key === 'base_url') outside(); } } }, extra || {}));
        }
        function outside() {
          var out = /^https?:\/\//i.test(f.base_url.trim()) && !isPrivateUrl(f.base_url);
          warn.hidden = !out;
          setText(warn, out ? '这是外面的服务：用它的时候，对话内容和你给它看的文件内容会发到这一家。公司的资料能不能发出去，先确认。' : '');
        }
        function draw() {
          clear(chips);
          presets.forEach(function (p) {
            chips.appendChild(h('button', { class: 'chip ep-preset' + (p.id === cur.id ? ' is-on' : ''), type: 'button', role: 'radio', 'aria-checked': p.id === cur.id ? 'true' : 'false', text: p.name,
              on: { click: function () { cur = p; f.base_url = p.base_url; f.model = ''; models = []; note.textContent = ''; draw(); } } }));
          });
          setText(hint, cur.hint);
          show(hint, !!cur.hint);
          var readBtn = h('button', { class: 'btn btn-sm', type: 'button', text: '读取模型列表' });
          readBtn.addEventListener('click', guard(function () {
            if (!f.base_url.trim()) throw new Error('先填地址。');
            note.textContent = '正在问…';
            return api('POST', '/api/models/list', { base_url: f.base_url.trim(), api_key: f.api_key, internal: isPrivateUrl(f.base_url) }).then(function (r) {
              models = strList(r && r.models);
              if (models.length && !f.model.trim()) f.model = models[0];
              draw();
              note.textContent = models.length ? '读到 ' + models.length + ' 个，在"模型"那一栏里挑。' : (str(r && r.note) || '没读到') + '。';
            }, function (err) { note.textContent = ''; throw err; });
          }));
          clear(fields);
          fields.appendChild(field('地址', inp('base_url', cur.ph || 'https://…/v1', 'mono'),
            cur.base_url ? '已经按这一家常用的填好，可以改；以它的文档为准。' : '填管理员给你的地址，一般以 /v1 结尾。'));
          fields.appendChild(field('密钥', inp('api_key', cur.key ? '这一家给你的 API Key' : '没有可留空', 'mono', 'password')));
          fields.appendChild(field('名称', inp('name', '可不填')));
          var mf = field('模型', h('div', { class: 'ep-model' }, inp('model', '点右边"读取模型列表"后挑，也可以自己填', 'mono', 'text', { list: 'ep-add-models' }), readBtn,
            h('datalist', { id: 'ep-add-models' }, models.map(function (m) { return h('option', { value: m }); }))), null);
          mf.classList.add('ep-model-field');
          fields.appendChild(mf);
          outside();
        }
        draw();
        addBox.appendChild(h('h3', { class: 'ep-add-title', text: '添加模型' }));
        addBox.appendChild(h('p', { class: 'small muted', text: '先选是哪一家，再填密钥、读取模型列表、挑一个。' }));
        addBox.appendChild(chips);
        addBox.appendChild(hint);
        addBox.appendChild(fields);
        addBox.appendChild(note);
        addBox.appendChild(warn);
        addBox.appendChild(h('div', { class: 'form-actions' },
          h('button', { class: 'btn btn-primary', type: 'button', text: '添加', on: { click: function () {
            var r = newEndpoint(f, cur);
            if (r.error) throw new Error(r.error);
            var list = endpointsToSave(eps).concat([r.endpoint]);
            return api('POST', '/api/settings', { endpoints: list }).then(function () {
              eps.push({ name: r.endpoint.name, base_url: r.endpoint.base_url, model: r.endpoint.model, api_key: r.endpoint.api_key, internal: r.endpoint.internal,
                context_window: '', max_output: '', max_images: '', image_tokens: '', thinking_request: 'auto', vision: 'auto', _orig: r.endpoint, _models: models, _note: '' });
              addBox.hidden = true;
              drawEps();
              toast('加上了「' + r.endpoint.name + '」。' + (eps.length > 1 ? '对话里打 /模型 可以换成它，或者在下面点"设为优先"。' : '现在可以开始对话了。'), 'info');
              capsReq = null;
              loadCaps().then(function () { if (alive()) drawEps(); });
              refreshFactsSoon();
              return refreshSettings();
            });
          } } }),
          h('button', { class: 'btn btn-ghost', type: 'button', text: '取消', on: { click: function () { addBox.hidden = true; } } })));
        if (addBox.scrollIntoView) addBox.scrollIntoView({ block: 'nearest' });
        var first = addBox.querySelector('.ep-preset');
        if (first && first.focus) { try { first.focus({ preventScroll: true }); } catch (e) { /* 老浏览器 */ } }
      }
      var autoAdd = !!S.modelAdd;
      if (S.modelAdd) { S.modelAdd = false; setTimeout(openAdd, 320); }
      var epBox = h('div', { class: 'eps' });
      function drawEps() {
        clear(epBox);
        eps.forEach(function (e, i) {
          var listId = 'ep-models-' + i;
          function inp(key, ph, cls, type, extra) {
            return h('input', Object.assign({ type: type || 'text', class: cls || '', value: e[key], placeholder: ph, 'aria-label': ph,
              on: { input: function (ev) { e[key] = ev.target.value; } } }, extra || {}));
          }
          var note = h('span', { class: 'small muted ep-note', text: e._note });
          var readBtn = h('button', { class: 'btn btn-ghost btn-sm lock-ok', type: 'button', text: '读取模型列表' });
          readBtn.addEventListener('click', guard(function () {
            if (!e.base_url.trim()) throw new Error('先填地址。');
            note.textContent = '正在问…';
            return api('POST', '/api/models/list', { base_url: e.base_url.trim(), api_key: e.api_key, internal: e.internal, name: e.name.trim() }).then(function (r) {
              e._models = strList(r && r.models);
              e._note = e._models.length ? '读到 ' + e._models.length + ' 个，在"模型"那一栏里挑。' : (str(r && r.note) || '没读到') + '。';
              if (e._models.length && !e.model.trim()) e.model = e._models[0];
              drawEps();
            }, function (err) { note.textContent = ''; throw err; });
          }));
          // 模型那一栏单独占一整行：模型名常常很长，挤在一角看不全
          var modelField = field('模型', h('div', { class: 'ep-model' }, inp('model', '模型名：点右边"读取模型列表"后可以挑，也可以自己填', 'mono', 'text', { list: listId }), readBtn,
            h('datalist', { id: listId }, e._models.map(function (m) { return h('option', { value: m }); }))), null);
          modelField.classList.add('ep-model-field');
          // 版本 34：这个模型现在按多大的上下文算、一次最多写多少、能不能看图——直接写在卡片上；下面三项可以自己定
          var cm = capsFor(e, i);
          var facts = h('p', { class: 'ep-facts', text: modelFacts(cm) });
          e._facts = facts;
          var vis = h('select', { 'aria-label': '看图' },
            h('option', { value: 'auto', text: '自动' + (cm && cm.source.vision === 'probe' && cm.vision != null ? '（检测到' + (cm.vision ? '能看图' : '不能看图') + '）' : '') }),
            h('option', { value: 'yes', text: '能' }), h('option', { value: 'no', text: '不能' }));
          vis.value = e.vision || 'auto';
          vis.addEventListener('change', function () { e.vision = vis.value; });
          var source = h('select', { 'aria-label': '上下文来源' },
            h('option', { value: 'catalog', text: '服务没报时按模型名认' }),
            h('option', { value: 'service', text: '仅按服务或手填' }));
          var allowCatalog = typeof e.context_from_name === 'boolean' ? e.context_from_name : true;   // 版本 37：默认按模型名认，和 capability.use_catalog 一致
          source.value = allowCatalog ? 'catalog' : 'service';
          source.addEventListener('change', function () { e.context_from_name = source.value === 'catalog'; });
          var wire = h('select', { 'aria-label': '思考参数' },
            h('option', { value: 'auto', text: '自动' }),
            h('option', { value: 'server', text: '不发送，使用服务默认值' }),
            h('option', { value: 'deepseek_off', text: '按 DeepSeek 接口关闭思考' }),
            h('option', { value: 'template_off', text: '按模型模板关闭思考' }));
          wire.value = e.thinking_request || 'auto';
          wire.addEventListener('change', function () { e.thinking_request = wire.value; });
          var sizes = h('div', { class: 'ep-sizes' },
            field('上下文来源', source, '模型服务报了大小就按它的。没报时按模型名认；自己部署时开得比公开的小，就选“仅按服务或手填”。'),
            field('上下文大小', inp('context_window', '自动', 'mono', 'text', { inputmode: 'numeric', 'aria-label': '上下文大小' }), '输入和输出共享的 token 数。服务上限更低时按较小值。'),
            field('一次最多写', inp('max_output', '自动', 'mono', 'text', { inputmode: 'numeric', 'aria-label': '一次最多写' }), '每次请求预留的输出 token 数。'),
            field('看图', vis, '仅在服务实际支持图片输入时选择“能”。'),
            field('每次最多图片', inp('max_images', '自动', 'mono', 'text', { inputmode: 'numeric', 'aria-label': '每次最多图片' }),
              '服务反馈更低上限时会自动收紧。填得比 6 大时，读扫描件一次也跟着多带几页。'),
            field('每张图预留', inp('image_tokens', '800', 'mono', 'text', { inputmode: 'numeric', 'aria-label': '每张图预留' }),
              '估算值（token）。按服务实测调整，影响分批和摘要。'),
            field('思考参数', wire, '只在网关明确要求时更改。工具调用需要回传思考内容的服务，请选其支持的关闭方式。'));
          // 版本 38：这 7 项平时不用动，收进"更多设置"；改过的会在标题上写"已改 N 项"，并且默认展开
          var changedCount = modelTweaks(e);
          var moreTag = h('span', { class: 'tag ep-adv-tag', text: changedCount ? '已改 ' + changedCount + ' 项' : '', hidden: !changedCount });
          var more = h('details', { class: 'ep-adv', open: e._open == null ? changedCount > 0 : !!e._open },
            h('summary', null, h('span', { text: '更多设置' }), h('span', { class: 'small muted', text: '上下文、输出长度、看图、思考，一般不用动' }), moreTag),
            sizes);
          more.addEventListener('toggle', function () { e._open = more.open; });
          more.addEventListener('input', function () { var n = modelTweaks(e); moreTag.textContent = n ? '已改 ' + n + ' 项' : ''; moreTag.hidden = !n; });
          more.addEventListener('change', function () { var n = modelTweaks(e); moreTag.textContent = n ? '已改 ' + n + ' 项' : ''; moreTag.hidden = !n; });
          var out = cm && cm.outside ? outsideRow(cm) : null;
          epBox.appendChild(h('div', { class: 'ep' + (i === 0 ? ' is-first' : '') },
            h('div', { class: 'ep-head' }, h('span', { class: 'ep-title', text: e.name.trim() || '模型服务 ' + (i + 1) }),
              i === 0 ? h('span', { class: 'tag', text: '优先用' }) : null,
              out ? h('span', { class: 'tag tag-bad', text: '在公司外面，没在用' }) : null),
            out,
            field('名称', inp('name', '起个自己认得的名字')),
            field('地址', inp('base_url', '管理员给的地址，以 /v1 结尾', 'mono'), 'OpenAI 兼容接口的地址，一般以 /v1 结尾。'),
            field('密钥', inp('api_key', '没有可留空', 'mono', 'password')),
            modelField,
            note,
            facts,
            more,
            h('div', { class: 'ep-actions' },
              i > 0 ? h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '设为优先',
                on: { click: function () { eps.splice(i, 1); eps.unshift(e); drawEps(); } } }) : null,
              h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '去掉这个服务',
                on: { click: function () { eps.splice(i, 1); drawEps(); } } }))));
        });
        if (!eps.length) epBox.appendChild(emptyRow('还没有模型，现在不能对话。在上面选一家，填好以后点"添加"。'));
        epBox.appendChild(h('button', { class: 'ep-more', type: 'button', on: { click: function () { openAdd(); } } },
          h('span', { class: 'ep-more-plus', 'aria-hidden': 'true', text: '+' }), h('span', { text: '添加别的模型' }),
          h('span', { class: 'small muted', text: '另一台机器上的、这台电脑上的 Ollama、或者 OpenAI、DeepSeek 这类云上的' })));
      }
      /** 这张卡片的"更多设置"里有几项不是默认值（版本 38）。 */
      function modelTweaks(e) {
        var n = 0;
        ['context_window', 'max_output', 'max_images', 'image_tokens'].forEach(function (k) { if (str(e[k]).trim()) n++; });
        if (e.vision && e.vision !== 'auto') n++;
        if (e.context_from_name === false) n++;
        if (e.thinking_request && e.thinking_request !== 'auto') n++;
        return n;
      }
      /** 这张卡片对应的检测结果（/api/capabilities 的 models 里的一条）：先按名字和模型名找，找不到按第几个。 */
      function capsFor(e, i) {
        var list = S.caps && Array.isArray(S.caps.models) ? S.caps.models : [];
        var nm = str(e._orig && e._orig.name) || e.name, md = str(e._orig && e._orig.model);
        var hit = list.filter(function (m) { return m.name === nm && m.model === md; });
        if (hit.length === 1) return hit[0];
        return e._orig && list[i] && list[i].model === md ? list[i] : null;
      }
      /** 刚加上、刚保存的模型，后台要检测几秒（能不能看图、上下文多大）：过一会儿只把那一行字换掉，不重画卡片
       *  （重画会把正在填的框的光标弄丢）。 */
      function refreshFactsSoon() {
        [2500, 7000].forEach(function (ms) {
          setTimeout(function () {
            if (!alive()) return;
            capsReq = null;
            loadCaps().then(function () {
              if (!alive()) return;
              eps.forEach(function (x, k) { if (x._facts) setText(x._facts, modelFacts(capsFor(x, k))); });
            });
          }, ms);
        });
      }
      /** 「资料不外传」开着、这个模型的地址在公司外面：说清楚它没在用，给一个"这是公司自己的地址"。 */
      function outsideRow(cm) {
        var host = cm.outside_host;
        return h('div', { class: 'ep-outside', role: 'note' },
          h('span', { text: '「资料不外传」开着，这个地址' + (host ? '（' + host + '）' : '') + '在公司外面，所以对话不会用这个模型。' }),
          host ? h('button', { class: 'btn btn-sm', type: 'button', text: '这是公司自己的地址', on: { click: guard(function () {
            if (!window.confirm('把 ' + host + ' 算作公司自己的地址？\n以后对话里的文件、资料库的内容会发给这个地址上的模型。')) return;
            var list = insideHosts.indexOf(host) < 0 ? insideHosts.concat([host]) : insideHosts;
            return api('POST', '/api/settings', { privacy: { inside_hosts: list } }).then(function (r) {
              var saved = r && r.config && r.config.privacy && r.config.privacy.inside_hosts;
              insideHosts = Array.isArray(saved) ? strList(saved) : list;
              capsReq = null;
              return loadCaps().then(function () { drawEps(); toast('记下了：' + host + ' 算公司里面。下一句开始会用这个模型。', 'info'); });
            });
          }) } }) : null);
      }
      drawEps();
      if (!eps.length && !autoAdd) openAdd();           // 一个模型都没有：直接把"添加模型"那张表打开
      loadCaps().then(function () { if (alive()) drawEps(); });      // 检测结果来了再画一次（上下文大小那一行）
      model.appendChild(epBox);
      var testOut = h('div', { class: 'test-out' });
      model.appendChild(h('div', { class: 'form-actions' },
        h('button', { class: 'btn btn-primary', type: 'button', text: '保存', on: { click: function () {
          var list = endpointsToSave(eps);
          if (!list.length) throw new Error('至少要有一个模型服务（填了地址的）。');
          var noModel = list.filter(function (x) { return !x.model; });
          if (noModel.length) throw new Error('「' + noModel[0].name + '」还没选模型：点"读取模型列表"挑一个，或者自己填模型名。');
          var wrong = null;
          eps.forEach(function (x) {
            if (!str(x.base_url).trim()) return;
            var a = sizeField(x.context_window, '上下文大小', 4096, 10000000), b2 = sizeField(x.max_output, '一次最多写', 256, 1000000);
            wrong = wrong || a.error || b2.error || sizeField(x.max_images, '每次最多图片', 1, 2147483647).error ||
              sizeField(x.image_tokens, '每张图预留', 1, 2147483647).error;
          });
          if (wrong) throw new Error(wrong);
          return api('POST', '/api/settings', { endpoints: list }).then(function (r) {
            // 存好以后把"原来的值"换成刚存的，再画一次：上下文大小那一行跟着变
            var saved = r && r.config && Array.isArray(r.config.endpoints) ? r.config.endpoints : null;
            var kept = eps.filter(function (x) { return str(x.base_url).trim(); });
            if (saved && saved.length === kept.length) kept.forEach(function (x, k) {
              var s = saved[k];
              x._orig = s;
              x.api_key = str(s.api_key);
              x.context_window = s.context_window ? String(s.context_window) : '';
              x.max_output = s.max_output ? String(s.max_output) : '';
              x.max_images = s.max_images ? String(s.max_images) : '';
              x.image_tokens = s.image_tokens ? String(s.image_tokens) : '';
              x.thinking_request = s.thinking_request || 'auto';
              x.context_from_name = s.context_from_name;
              x.vision = s.caps && s.caps.vision === true ? 'yes' : s.caps && s.caps.vision === false ? 'no' : 'auto';
            });
            toast('模型已保存。下一句开始生效。', 'info');
            capsReq = null;
            loadCaps().then(function () { if (alive()) drawEps(); });
            refreshFactsSoon();
            return refreshSettings();
          });
        } } }),
        h('button', { class: 'btn lock-ok', type: 'button', text: '测试连接', on: { click: function (ev) {
          var b = ev.currentTarget;
          b.disabled = true;
          clear(testOut);
          testOut.appendChild(h('p', { class: 'muted small', text: '正在测试已保存的模型服务，最多等几秒…' }));
          return api('POST', '/api/settings/test').then(function (res) {
            b.disabled = false;
            clear(testOut);
            var rows = Array.isArray(res) ? res : (res && typeof res === 'object' ? Object.keys(res).map(function (k) {
              var v = res[k]; return v && typeof v === 'object' ? Object.assign({ name: k }, v) : { name: k, ok: !!v, detail: str(v) };
            }) : []);
            if (!rows.length) testOut.appendChild(h('p', { class: 'muted small', text: '没有可测试的地址。' }));
            rows.forEach(function (r) {
              testOut.appendChild(h('div', { class: 'test-row ' + (r.ok ? 'is-ok' : 'is-bad') },
                h('span', { class: 'mono', text: r.name || '' }),
                h('span', { class: 'test-state', text: r.ok ? (r.model_found === false ? '通了，但没找到填写的模型名' : '通了') : '不通' }),
                h('span', { class: 'small muted', text: r.detail || '' })));
            });
          }, function (e) { b.disabled = false; clear(testOut); throw e; });
        } } })));
      model.appendChild(testOut);
      put('model', lockSection(model, locked, ['endpoints']));

      if (conf.model && typeof conf.model.local_ocr === 'boolean') {
        var reading = section('文件阅读', '能看图的模型会直接看原图，核对金额和编号时也一样。图片超过单批上限时分批阅读。');
        var ocrField = h('select', { 'aria-label': '对话中的本机文字识别' },
          h('option', { value: 'auto', text: '只在模型不能看图或我明确要求时使用' }),
          h('option', { value: 'off', text: '始终关闭' }));
        ocrField.value = conf.model.local_ocr ? 'auto' : 'off';
        ocrField.addEventListener('change', guard(function () {
          var enabled = ocrField.value === 'auto';
          ocrField.disabled = true;
          return api('POST', '/api/settings', { model: { local_ocr: enabled } }).then(function () {
            conf.model.local_ocr = enabled;
            ocrField.disabled = false;
            toast('文件阅读设置已保存。', 'info');
            capsReq = null;
            return loadCaps();
          }, function (err) {
            ocrField.disabled = false;
            ocrField.value = conf.model.local_ocr ? 'auto' : 'off';
            throw err;
          });
        }));
        reading.appendChild(field('对话中的本机文字识别（OCR）', ocrField,
          '选择后自动保存。关闭后纯文字模型无法读取扫描图片。资料库建立索引的方式不受影响。'));
        put('model', lockSection(reading, locked, ['model.local_ocr']));
      }

      // 模型能力（老后端没有这个接口时不显示）
      if (S.caps && !S.caps.missing) put('model', capsSection());
      // 语义检索（新后端才有：设置里有 embedding，或者功能列表里有 semantic_search）
      if ((conf.embedding && typeof conf.embedding === 'object') || (S.caps && S.caps.byId && S.caps.byId.semantic_search)) put('advanced', lockSection(semanticSection(conf), locked, ['embedding', 'rerank', 'kb.top_k']));
      // 第 3.5、3.8、1.3 节：工具按需加载、重复调用检测、文档摘要
      if ((conf.tools && typeof conf.tools === 'object') || (conf.kb && 'cards' in conf.kb)) put('advanced', kernelExtSection(conf, locked));

      // 2. 批准方式
      var mode = section('批准方式', '所有窗口共用，影响后续操作。工具、网站和公司规则仍生效，已有审批需单独处理。');
      mode.id = 'approval-section';
      var radios = h('div', { class: 'radios', role: 'radiogroup', 'aria-label': '批准方式' });
      MODES.forEach(function (m) {
        var r = h('input', { type: 'radio', name: 'approval_mode', value: m.id, checked: (conf.approval_mode || 'auto') === m.id,
          on: { change: function () { return setMode(m.id); } } });
        radios.appendChild(h('label', { class: 'radio' }, r, h('span', { class: 'radio-text' },
          h('span', { class: 'radio-label', text: m.label }), h('span', { class: 'radio-desc', text: m.desc }))));
      });
      mode.appendChild(radios);
      lockSection(mode, locked, ['approval_mode']);
      put('approval', mode);

      // 资料不外传（版本 33；新版后端才有：设置里有 privacy）
      if (conf.privacy && typeof conf.privacy === 'object') {
        put('approval', lockSection(privacySection(conf.privacy, d.privacy && d.privacy.outside_models), locked, ['privacy']));
      }

      // 正在做的时候又发了一句：排队还是打断（新版后端才有：设置里有 chat）
      if (conf.chat && typeof conf.chat === 'object') put('chat', busyInputSection(conf.chat));

      // 连续做多久停下来问（版本 33：默认不限）
      if (conf.budgets && typeof conf.budgets === 'object') put('chat', limitsSection(conf.budgets, conf.browser, conf.subagents, conf.desktop, locked, conf.tools));

      // 操作网页（新版后端才有：设置里有 browser，或者功能列表里有它）
      if ((conf.browser && typeof conf.browser === 'object') || (S.caps && S.caps.byId && S.caps.byId.browser)) {
        put('web', lockSection(browserSection(conf.browser || {}), locked, ['browser.allowed_domains', 'browser.blocked_domains']));
      }

      // 所在地（新版后端才有：设置里有 user_location）
      if (typeof conf.user_location === 'string') put('chat', locationSection(conf));

      // 对所有对话的要求、通知（版本 21）
      if (typeof conf.instructions === 'string') put('chat', lockSection(instructionsSection(conf), locked, ['instructions']), true);
      put('chat', notifySection());

      // 3. 当前工作文件夹
      var w = ws();
      if (w) {
        var wname = h('input', { type: 'text', value: w.name || '', maxlength: 60 });
        var instr = h('textarea', { rows: 4, value: w.instructions || '', placeholder: '例如：这里是华东区的经营数据。金额单位是万元。生成的文件放到“输出”文件夹。' });
        var egress = h('select', {},
          // 版本 29：这一项管的是打开、读没进允许名单的网站前问不问（以前写的"只走公司内网"并不准）
          h('option', { value: 'intranet', text: '打开或读没允许过的网站前先问（推荐）' }),
          h('option', { value: 'open', text: '直接打开，不用问' }));
        egress.value = w.egress === 'open' ? 'open' : 'intranet';
        var wsec = section(w.is_default ? '默认文件夹' : '当前文件夹', '这些说明每次都会告诉 Agent。也可以在文件夹里放一个 AGENT.md，效果一样。');
        wsec.appendChild(h('p', { class: 'mono small muted', text: w.path }));
        wsec.appendChild(inlineForm([field('名称', wname), field('给 Agent 的说明', instr), field('打开网站', egress)], '保存', function () {
          return api('PATCH', '/api/workspaces/' + encodeURIComponent(w.id), { name: wname.value.trim(), instructions: instr.value, egress: egress.value })
            .then(function (nw) {
              if (nw && nw.id) { for (var i = 0; i < S.workspaces.length; i++) if (S.workspaces[i].id === nw.id) S.workspaces[i] = nw; }
              renderWorkspace();
              toast('已保存。', 'info');
            });
        }));
        if (!w.is_default && w.id !== S.defaultWs) wsec.appendChild(h('div', { class: 'form-actions' }, h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button',
          text: '不再使用这个文件夹', on: { click: confirmThen('不再使用「' + w.name + '」？只是从列表里去掉，文件夹里的文件不会动。', function () {
            return api('DELETE', '/api/workspaces/' + encodeURIComponent(w.id)).then(function () {
              S.workspaces = S.workspaces.filter(function (x) { return x.id !== w.id; });
              S.wsId = null;
              return loadState().then(function () { go(S.workspaces.length ? '#/new' : '#/add'); });
            });
          }) } })));
        put('folder', wsec);
      }

      // 语音识别
      put('voice', lockSection(asrSection(conf.asr || {}), locked, ['asr']));

      // 多端接入（版本 28）。老后端的设置里没有 gateway：这一类就不出现
      if (conf.gateway && typeof conf.gateway === 'object') put('channels', channelsSection());

      // 4. 联网
      var web = conf.web || {};
      var webOn = h('input', { type: 'checkbox', checked: !!web.enabled });
      var searchUrl = h('input', { type: 'text', class: 'mono', value: web.search_url || '', placeholder: 'http://内网搜索服务/search' });
      // 版本 21：搜索不用自己搭服务了。新版后端的设置里有 provider；老后端没有时还是原来的两项
      var hasProv = typeof web.provider === 'string';
      var prov = h('select', { 'aria-label': '用哪家搜索' });
      WEB_PROVIDERS.forEach(function (p) { prov.appendChild(h('option', { value: p.id, text: p.label })); });
      prov.value = WEB_PROVIDERS.some(function (p) { return p.id === web.provider; }) ? web.provider : 'auto';
      var webKey = h('input', { type: 'password', class: 'mono', value: str(web.api_key), autocomplete: 'off', placeholder: '只有 Tavily、Brave 要填' });
      var ghOn = h('input', { type: 'checkbox', checked: web.github !== false });
      var wsec2 = section('联网', hasProv
        ? '打开后我可以联网搜索：只把搜索词发给选定的那一家搜索服务。默认用 DuckDuckGo，不用钥匙。抓取任意网页另外要把文件夹的“网络”设成允许访问外部。'
        : '默认关闭。打开后 Agent 可以抓取网页、搜索（需要公司提供兼容 SearXNG 的搜索服务）。');
      var webFields = [h('label', { class: 'check' }, webOn, h('span', { text: hasProv ? '允许联网搜索' : '允许 Agent 联网' }))];
      if (hasProv) webFields.push(field('用哪家搜索', prov));
      webFields.push(field(hasProv ? '自建搜索服务的地址（兼容 SearXNG）' : '搜索服务地址', searchUrl));
      if (hasProv) {
        webFields.push(field('钥匙', webKey));
        webFields.push(h('label', { class: 'check' }, ghOn, h('span', { text: '可以在 GitHub 上找开源项目' })));
      }
      wsec2.appendChild(inlineForm(webFields, '保存', function () {
        var patch = { enabled: webOn.checked, search_url: searchUrl.value.trim() };
        if (hasProv) { patch.provider = prov.value; patch.api_key = webKey.value; patch.github = ghOn.checked; }
        return api('POST', '/api/settings', { web: patch })
          .then(function () { toast('联网设置已保存。新对话开始生效。', 'info'); });
      }));
      lockSection(wsec2, locked, ['web']);
      put('web', wsec2, true);
      // 钩子（docs/钩子.md）。老后端没有 /api/hooks 时这一节自己不显示
      put('advanced', hooksSection());

      // 5. 每个工具
      var tsec = section('每个动作单独设置', '单独规则优先。删除、直接改原件、个人 Chrome 提交和 Windows 控件输入不能设为免确认。');
      if (!tools.length) tsec.appendChild(emptyRow('没有读到工具列表。'));
      else {
        var tbl = h('table', { class: 'table' }, h('thead', {}, h('tr', {},
          h('th', { text: '动作' }), h('th', { text: '影响' }), h('th', { text: '怎么处理' }))));
        var tb = h('tbody');
        tools.forEach(function (t) {
          var sel = h('select', { 'data-tool-setting': t.name, 'aria-label': toolInfo(t.name, {}).verb + ' 怎么处理' });
          var choices = ['default', 'allow', 'ask', 'deny'];
          if (t.name === 'read_file') choices.splice(1, 0, 'allow_inside');
          choices.forEach(function (k) {
            sel.appendChild(h('option', { value: k, text: k === 'allow' && t.name === 'read_file' ? '直接读（含工作区外）' : SETTING_TEXT[k] }));
          });
          sel.value = SETTING_TEXT[t.setting] ? t.setting : 'default';
          sel.addEventListener('change', guard(function () {
            var val = sel.value;
            sel.disabled = true;
            return api('POST', '/api/settings/tool', { tool: t.name, setting: val }).then(function () {
              toast('「' + toolInfo(t.name, {}).verb + '」改为' + sel.options[sel.selectedIndex].text + '。', 'info');
              return refreshSettings();
            }, function (e) { syncApprovalPanel(); throw e; }).finally(function () { sel.disabled = false; });
          }));
          tb.appendChild(h('tr', {},
            h('td', {}, h('div', { text: toolInfo(t.name, {}).verb }), h('div', { class: 'small muted' },
              h('span', { class: 'mono', text: t.name }), t.desc ? '  ' + clip(t.desc, 60) : '')),
            h('td', {}, h('span', { class: 'risk risk-' + (t.risk || 'unknown'), text: riskLabel(t.risk) })),
            h('td', {}, sel)));
        });
        tbl.appendChild(tb);
        tsec.appendChild(h('div', { class: 'table-wrap' }, tbl));
      }
      put('approval', tsec);

      // 6. 审计
      var asec = section('操作记录', '每个动作都有记录：什么时候、做了什么、谁批准的、结果如何。');
      var auditBox = h('div', {});
      asec.appendChild(h('div', { class: 'form-actions' }, h('button', { class: 'btn', type: 'button', text: '查看最近 100 条',
        on: { click: function () { return loadAudit(auditBox); } } })));
      asec.appendChild(auditBox);
      put('approval', asec);

      // 内核和版本；内核的提示（给开发者看的原话）只放在这里
      var ksec = section('执行内核', 'Agent 用哪套程序来安排步骤。');
      var about = h('dl', { class: 'about' },
        h('dt', { text: '内核' }), h('dd', { text: kernelLabel(S.info.kernel) }));
      if (S.info.version) append(about, [h('dt', { text: '版本' }), h('dd', { class: 'mono', text: str(S.info.version) })]);
      if (S.info.mock) append(about, [h('dt', { text: '模式' }), h('dd', { text: '演示模式，没有连接真实模型' })]);
      ksec.appendChild(about);
      if (S.info.kernel_notice) ksec.appendChild(h('p', { class: 'kernel-notice', text: str(S.info.kernel_notice) }));
      put('advanced', ksec);
      // 第 5 节：公司共享目录（老后端没有 /api/shared 时不显示）
      if (S.shared && !S.shared.missing) put('shared', sharedSection(conf.shared || {}, locked));
      S.settingsNav = settingsShell(body, groups, settingsSummary(conf, { theme: themeLabel(), kernel: S.info && S.info.kernel }), str(arg));
      refreshSettings();
    });
  }

  /* ---------------- 设置页：被公司锁住的项、工具和摘要、公司共享目录（第 7.5 节） ---------------- */

  /** 这一节里有被锁住的键：整节置灰，标题旁写"由公司统一设置"。返回这一节（方便链式写）。 */
  function lockSection(sec, locked, keys) {
    if (!sec) return sec;
    var hit = [];
    keys.forEach(function (k) { lockedUnder(locked, k).forEach(function (x) { if (hit.indexOf(x) < 0) hit.push(x); }); });
    if (!hit.length) return sec;
    sec.classList.add('is-locked');
    // "测试"这类只读的按钮（带 lock-ok）照样能点
    var all = sec.querySelectorAll('input, select, textarea, button:not(.lock-ok)');
    for (var i = 0; i < all.length; i++) { all[i].disabled = true; all[i].setAttribute('aria-disabled', 'true'); }
    var which = hit.length > 1 || hit[0] !== keys[0] ? '：' + hit.map(settingKeyText).join('、') : '';
    var note = h('p', { class: 'locked-note', role: 'note' }, icon('lock', 13),
      h('span', { text: '由公司统一设置' + which + '。要改请找' + (S.shared && S.shared.contact ? S.shared.contact : ' IT 同事') + '。' }));
    var title = sec.querySelector('.panel-title');
    if (title && title.parentNode) title.parentNode.insertBefore(note, title.nextSibling);
    else sec.insertBefore(note, sec.firstChild);
    return sec;
  }

  function kernelExtSection(conf, locked) {
    var tc = conf.tools && typeof conf.tools === 'object' ? conf.tools : {};
    var kb = conf.kb && typeof conf.kb === 'object' ? conf.kb : {};
    var sec = section('工具和摘要', '给上下文小的本地模型省地方。一般不用改。');
    sec.classList.add('kext');
    var lazy = h('select', { 'aria-label': '工具按需加载' },
      h('option', { value: 'auto', text: '自动（模型的上下文小于 64K 时开）' }), h('option', { value: 'on', text: '开' }), h('option', { value: 'off', text: '关（每次都带上全部工具）' }));
    lazy.value = ['auto', 'on', 'off'].indexOf(str(tc.lazy)) >= 0 ? str(tc.lazy) : 'auto';
    var guardN = h('input', { type: 'number', min: '0', max: '10', class: 'num-input', value: String(typeof tc.loop_guard === 'number' ? tc.loop_guard : 3), 'aria-label': '重复几次就拦下' });
    var cards = h('select', { 'aria-label': '文档摘要' }, h('option', { value: 'auto', text: '自动（模型空闲时在后台写）' }), h('option', { value: 'off', text: '关（只有目录和开头摘录）' }));
    cards.value = str(kb.cards) === 'off' ? 'off' : 'auto';
    var fLazy = field('工具按需加载', lazy, '开着时一开始只带常用的几组工具，要用别的再加载。'),
        fGuard = field('重复调用检测', guardN, '同一个动作、同样的参数连续几次结果都一样，就拦下来让它换个做法。0 表示不拦。默认 3。'),
        fCards = field('文档摘要', cards, '每份资料一段摘要，用来回答"这份文件讲什么""哪些文件管审批"。');
    [[fLazy, 'tools.lazy'], [fGuard, 'tools.loop_guard'], [fCards, 'kb.cards']].forEach(function (x) {
      if (!isLocked(locked, x[1])) return;
      x[0].classList.add('is-locked');
      var c = x[0].querySelector('input, select'); if (c) c.disabled = true;
      x[0].appendChild(h('span', { class: 'locked-note is-inline' }, icon('lock', 12), h('span', { text: '由公司统一设置' })));
    });
    if (conf.tools) { sec.appendChild(fLazy); sec.appendChild(fGuard); }
    if ('cards' in kb) sec.appendChild(fCards);
    sec.appendChild(h('div', { class: 'form-actions' }, h('button', { class: 'btn btn-primary', type: 'button', text: '保存', on: { click: function () {
      var n = parseInt(guardN.value, 10);
      if (!(n >= 0 && n <= 10)) throw new Error('重复调用检测：填 0 到 10。');
      var body = {};
      if (conf.tools) {
        body.tools = {};
        if (!isLocked(locked, 'tools.lazy')) body.tools.lazy = lazy.value;
        if (!isLocked(locked, 'tools.loop_guard')) body.tools.loop_guard = n;
        if (!Object.keys(body.tools).length) delete body.tools;
      }
      if ('cards' in kb && !isLocked(locked, 'kb.cards')) body.kb = { cards: cards.value };
      if (!Object.keys(body).length) return;
      return api('POST', '/api/settings', body).then(function () { toast('已保存。新的一轮对话开始生效。', 'info'); });
    } } })));
    return sec;
  }

  /** 共享目录换了或检查过：公司的设置、技能、模板、资料库可能变了，重新取；设置页重画（锁住的项跟着变）。 */
  function afterSharedChange(quiet) {
    S.tplBy = {};
    SL.skills = null;
    loadTemplates();
    loadLibrariesFresh();
    syncTheme();
    loadState().then(null, function () {});
    if (!quiet && S.route === 'page' && S.pageName === 'settings') {
      var path = parseHash(location.hash).path.split('/');
      // 重新读取公司锁定的选项，保留当前设置分类及同步结果。用户已离开本页时不抢回焦点。
      if (path[0] !== 'settings') return;
      var sc = $('view-page'), y = sc ? sc.scrollTop : 0, hash = location.hash;
      Promise.resolve(renderPage('settings', path[1] || '')).then(function () {
        if (sc && location.hash === hash) sc.scrollTop = y;
      });
    }
  }

  function sharedSection(sconf, locked) {
    var sec = section('公司共享目录', '公司在共享盘上放一个文件夹：统一的设置、技能、模板和建好的资料库。填上它的路径，这台电脑就跟着公司的走。');
    var dir = h('input', { type: 'text', class: 'mono', value: str(sconf.dir) || (S.shared && S.shared.dir) || '', placeholder: '例如：\\\\fileserver\\CompanyAgent  或  /Volumes/共享盘/CompanyAgent',
      'aria-label': '共享目录的路径' });
    var m0 = typeof sconf.sync_minutes === 'number' ? sconf.sync_minutes : S.shared && S.shared.sync_minutes != null ? S.shared.sync_minutes : 30;
    var mins = h('input', { type: 'number', min: '0', max: '1440', class: 'num-input', value: String(m0), 'aria-label': '多久看一次更新（分钟）' });
    var out = h('div', { class: 'shared-out', 'aria-live': 'polite' });
    function drawState() {
      clear(out);
      var sh = S.shared || {};
      var stt = sharedStateText(sh);
      out.appendChild(h('div', { class: 'shared-state' },
        h('span', { class: 'lib-state tone-' + stt.tone }, h('span', { class: 'lib-dot', 'aria-hidden': 'true' }), stt.text),
        sh.checked ? h('span', { class: 'small muted', text: '上次检查 ' + relativeTime(sh.checked) }) : null,
        sh.synced && sh.ok ? h('span', { class: 'small muted', text: '上次同步 ' + relativeTime(sh.synced) }) : null));
      if (!sh.configured) return;
      var facts = h('dl', { class: 'about' });
      if (sh.name) append(facts, [h('dt', { text: '公司' }), h('dd', { text: sh.name })]);
      if (sh.contact) append(facts, [h('dt', { text: '有事找' }), h('dd', { text: sh.contact })]);
      append(facts, [h('dt', { text: '内容' }), h('dd', { text: [sh.skills + ' 个技能', sh.templates + ' 条模板', sh.libraries.length + ' 个资料库'].join(' · ') })]);
      if (sh.locked.length) append(facts, [h('dt', { text: '公司定死的' }), h('dd', { text: sh.locked.map(settingKeyText).join('、') })]);
      if (sh.defaults.length) append(facts, [h('dt', { text: '公司给的默认' }), h('dd', { text: sh.defaults.map(settingKeyText).join('、') + '（这台电脑改过的以这台为准）' })]);
      out.appendChild(facts);
      if (sh.libraries.length) {
        var tb = h('tbody');
        sh.libraries.forEach(function (l) {
          tb.appendChild(h('tr', {},
            h('td', { text: l.name }),
            h('td', { class: 'small', text: sharedLibText(l) }),
            h('td', { class: 'num mono', text: groupNum(l.docs) + ' 份' }),
            h('td', { class: 'small' + (l.vectors === 'mismatch' ? ' is-warn' : '') },
              h('span', { text: VECTORS_TEXT[l.vectors] || '' }),
              l.vectors_why ? h('span', { class: 'shared-why', text: l.vectors_why }) : null,
              l.error ? h('span', { class: 'shared-why is-err', text: l.error }) : null,
              !l.enabled ? h('span', { class: 'shared-why', text: '这台电脑上停用了' }) : null)));
        });
        out.appendChild(h('div', { class: 'table-wrap' }, h('table', { class: 'table shared-libs' },
          h('thead', {}, h('tr', {}, h('th', { text: '资料库' }), h('th', { text: '版本' }), h('th', { class: 'num', text: '文件' }), h('th', { text: '检索' }))), tb)));
      }
      // 连不上时状态那一行已经说了"用的是上次同步的内容"，notes 里同样意思的那句不再重复
      sh.notes.filter(function (n) { return sh.ok || !/^连不上共享目录/.test(n); }).forEach(function (n) { out.appendChild(h('div', { class: 'feature-off shared-note', role: 'note' }, h('span', { class: 'feature-off-text', text: n }))); });
      if (sh.ignored.length) {
        out.appendChild(h('div', { class: 'kv-caption', text: '没有用上的公司设置' }));
        var ul = h('ul', { class: 'shared-ignored' });
        sh.ignored.forEach(function (x) { ul.appendChild(h('li', {}, h('span', { class: 'mono', text: x.key }), h('span', { class: 'muted', text: x.why || '不在可以下发的范围里' }))); });
        out.appendChild(ul);
      }
    }
    drawState();
    sec.appendChild(h('div', { class: 'shared-row' }, field('路径', dir, '只读的共享文件夹最好。空着就是不用，一切照旧。'),
      field('多久看一次更新', h('span', { class: 'inline-num' }, mins, h('span', { class: 'muted small', text: '分钟' })), '填 0 就只在打开程序和点"检查"时看。')));
    sec.appendChild(h('div', { class: 'form-actions' },
      h('button', { class: 'btn btn-primary', type: 'button', text: '保存并检查', on: { click: function (e) {
        var n = parseInt(mins.value, 10);
        if (!(n === 0 || (n >= 5 && n <= 1440))) throw new Error('多久看一次更新：填 5 到 1440 分钟，或者填 0（只在打开程序和点"检查"时看）。');
        var b = e.currentTarget; b.disabled = true;
        return api('POST', '/api/settings', { shared: { dir: dir.value.trim(), sync_minutes: n } }).then(function () {
          return loadShared('check');
        }).then(function () {
          b.disabled = false; drawState();
          toast(!dir.value.trim() ? '不用共享目录了。' : S.shared && S.shared.ok ? '连上了共享目录。' : '保存了，但现在连不上这个目录。看看路径对不对、共享盘有没有挂上。', 'info');
          afterSharedChange();
        }, function (ex) { b.disabled = false; throw ex; });
      } } }),
      h('button', { class: 'btn', type: 'button', text: '检查', title: '马上看一遍共享目录有没有更新', on: { click: function (e) {
        var b = e.currentTarget; b.disabled = true;
        return loadShared('check').then(function () { b.disabled = false; drawState(); afterSharedChange(true); }, function (ex) { b.disabled = false; throw ex; });
      } } })));
    sec.appendChild(out);
    return lockSection(sec, locked, ['shared']);
  }

  /* ---------------- 设置页：我的模板（第 7.3 节） ---------------- */

  var TPL_PARSE = { missing: false };

  /** 本机的模板：列出、新建、改、删。GET /api/templates 的每项带 source（新后端）时才显示。 */
  function myTemplatesSection(all) {
    var sec = section('我的模板', '常用的说法存成模板，新对话页和 / 指令里都能点。用 {{月份:month}} 这样的写法留空，点了先填空再放进输入框。');
    var box = h('div', { class: 'mytpl-list' });
    var rows = all.filter(function (t) { return t && str(t.source) === 'user'; });
    function reload() {
      return api('GET', '/api/templates').then(function (d) {
        rows = (Array.isArray(d) ? d : []).filter(function (t) { return t && str(t.source) === 'user'; });
        S.tplBy = {};
        loadTemplates();
        draw();
      });
    }
    function draw() {
      clear(box);
      if (!rows.length) box.appendChild(emptyRow('还没有。点"新建模板"，写一段常说的话。'));
      rows.forEach(function (t) { box.appendChild(row(t)); });
    }
    function row(t) {
      var el = h('div', { class: 'row mytpl' });
      var ps = tplParams(t);
      append(el, [h('div', { class: 'row-main' },
          h('div', { class: 'row-title' }, h('span', { text: str(t.title) || '没起名字' }),
            t.mode ? h('span', { class: 'tag', text: modeName(str(t.mode)) || str(t.mode) }) : null,
            t.role ? h('span', { class: 'tag', text: str(t.role) }) : null),
          h('div', { class: 'row-text small', text: clip(str(t.prompt), 160) }),
          ps.length ? h('div', { class: 'small muted', text: '要填：' + ps.map(function (p) { return p.label; }).join('、') }) : null),
        h('div', { class: 'row-actions' },
          h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '改', on: { click: function () { el.parentNode.replaceChild(editor(t), el); } } }),
          h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删',
            on: { click: confirmThen('删掉模板「' + (str(t.title) || '没起名字') + '」？', function () {
              return api('DELETE', '/api/templates/' + encodeURIComponent(t.id)).then(reload);
            }) } }))]);
      return el;
    }
    function editor(t) {
      var title = h('input', { type: 'text', maxlength: 40, value: t ? str(t.title) : '', placeholder: '例如：月度经营分析' });
      var prompt = h('textarea', { rows: 4, value: t ? str(t.prompt) : '', placeholder: '例如：分析 {{月份:month}} 的经营数据，重点看{{部门:choice=销售|市场|财务}}，{{备注?}}' });
      var role = h('input', { type: 'text', maxlength: 20, value: t ? str(t.role) : '', placeholder: '例如：财务（不填归到"通用"）' });
      var mode = h('select', {}, h('option', { value: '', text: '两种模式都用' }),
        (S.modes || []).map(function (m) { return h('option', { value: m.id, text: m.name }); }));
      mode.value = t ? str(t.mode) : '';
      var live = h('div', { class: 'tpl-live', 'aria-live': 'polite' });
      function preview() {
        clear(live);
        var ps = parseTplParams(prompt.value), bad = tplSlotProblems(prompt.value);
        if (!ps.length && !bad.length) live.appendChild(h('span', { class: 'muted', text: '没有要填的空：点了直接放进输入框。' }));
        else if (ps.length) live.appendChild(h('span', {}, h('span', { class: 'muted', text: '解析出 ' + ps.length + ' 个空：' }),
          tplParamsText(ps).map(function (x) { return h('span', { class: 'tag', text: x }); })));
        if (bad.length) live.appendChild(h('span', { class: 'tpl-bad', text: '这几处写法不对，会当普通文字：' + bad.join(' ') +
          '。类型只能是 text、month、date、number、file、library、choice；choice 要写选项，例如 {{部门:choice=销售|市场}}' }));
      }
      // 新后端有 POST /api/templates/parse：以它的解析和报错为准（停顿 300 毫秒再问）；没有就用本地的
      var ptimer = null, pseq = 0;
      function remote() {
        if (TPL_PARSE.missing) return;
        clearTimeout(ptimer);
        ptimer = setTimeout(function () {
          var me = ++pseq, text = prompt.value;
          api('POST', '/api/templates/parse', { prompt: text }).then(function (d) {
            if (me !== pseq || !d) return;
            var ps = normTplParams(d.params), errs = strList(d.errors);
            clear(live);
            if (!ps.length && !errs.length) live.appendChild(h('span', { class: 'muted', text: '没有要填的空：点了直接放进输入框。' }));
            else if (ps.length) live.appendChild(h('span', {}, h('span', { class: 'muted', text: '解析出 ' + ps.length + ' 个空：' }),
              tplParamsText(ps).map(function (x) { return h('span', { class: 'tag', text: x }); })));
            errs.forEach(function (e) { live.appendChild(h('span', { class: 'tpl-bad', text: e })); });
          }, function (e) { if (e && (e.missing || e.status === 404 || e.status === 405)) TPL_PARSE.missing = true; });
        }, 300);
      }
      prompt.addEventListener('input', function () { preview(); remote(); });
      preview();
      remote();
      var form = inlineForm([field('名字', title), field('要说的话', prompt), live, h('div', { class: 'ep ep2' }, field('分组', role), field('用在', mode))],
        t ? '保存' : '存成模板', function () {
          var body = { title: title.value.trim(), prompt: prompt.value.trim(), role: role.value.trim() || undefined, mode: mode.value || undefined };
          if (!body.title || !body.prompt) throw new Error('名字和要说的话都要写。');
          var req = t ? api('PATCH', '/api/templates/' + encodeURIComponent(t.id), body) : api('POST', '/api/templates', body);
          return req.then(function () { toast(t ? '模板改好了。' : '存好了。新对话页和 / 指令里都能找到它。', 'info'); return reload().then(function () { addBtn.hidden = false; }); });
        });
      form.classList.add('mytpl-edit');
      form.querySelector('.form-actions').appendChild(h('button', { class: 'btn btn-ghost', type: 'button', text: '算了', on: { click: function () { draw(); addBtn.hidden = false; addBtn.focus(); } } }));
      form.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !e.isComposing) { e.preventDefault(); e.stopPropagation(); draw(); addBtn.hidden = false; addBtn.focus(); } });
      setTimeout(function () { title.focus(); }, 0);
      return form;
    }
    var addBtn = h('button', { class: 'btn btn-sm', type: 'button', text: '新建模板', on: { click: function () {
      addBtn.hidden = true;
      box.insertBefore(editor(null), box.firstChild);
      var empty = box.querySelector('.list-empty'); if (empty) empty.parentNode.removeChild(empty);
    } } });
    var head = h('div', { class: 'panel-head' });
    var ttl = sec.querySelector('.panel-title');
    sec.insertBefore(head, ttl);
    head.appendChild(ttl);
    head.appendChild(addBtn);
    draw();
    sec.appendChild(box);
    return sec;
  }

  /** 设置页"钩子"（docs/钩子.md）：总开关、每条钩子和它最近一次的结果、添加 / 改 / 删 / 试一下。
   * 钩子整项保存在本机的 settings.json 里（POST /api/settings {hooks: {enabled, rules}}）。 */
  function hooksSection() {
    var sec = section('钩子', '到了固定的时机，自动运行你写的命令：动手之前先检查一遍，做完了发个通知。钩子能拦下一步、能要求先问你，不能替你批准。');
    var box = h('div', { class: 'hooks' });
    sec.appendChild(box);
    sec.hidden = true;                      // 读到了再显示
    var st = null;                          // normalizeHooks 的结果
    var editing = null;                     // 正在改的那条的 id；'' 是新加的；null 是没在改
    var tests = {};                         // 钩子 id（表单用 '*'）→ 试一下的结果

    function load() {
      return api('GET', '/api/hooks').then(function (d) { st = normalizeHooks(d); sec.hidden = false; draw(); },
        function (e) { if (e && e.missing) { sec.hidden = true; return; } throw e; });
    }
    function save(rules, enabled) {
      return api('POST', '/api/settings', { hooks: { enabled: enabled, rules: rules.map(hookRuleBody) } }).then(load);
    }

    function testOut(r) {
      if (!r) return null;
      var bad = r.outcome === 'error', held = r.outcome === 'deny' || r.outcome === 'ask';
      var out = h('div', { class: 'hook-test ' + (bad ? 'is-bad' : held ? 'is-warn' : 'is-ok'), role: 'status' },
        h('p', { class: 'hook-test-head' }, h('span', { class: 'test-state', text: hookTestText(r) }),
          h('span', { class: 'muted small', text: '退出码 ' + str(r.code) + ' · ' + Math.round(Number(r.ms) || 0) + ' 毫秒 · 用的是一份样例情况' })));
      if (r.matched === false) out.appendChild(h('p', { class: 'hook-test-note', text: '注意：没有找到对得上「只管哪些」的例子，这次是拿默认的样例试的。真用的时候，对不上的不会运行这条钩子，检查一下有没有写错。' }));
      if (r.context) out.appendChild(h('details', { class: 'arg-long' }, h('summary', {}, h('span', { text: '补充给模型的话' })), h('pre', { class: 'raw mono', text: str(r.context) })));
      if (str(r.stdout).trim()) out.appendChild(h('details', { class: 'arg-long' }, h('summary', {}, h('span', { text: '标准输出' })), h('pre', { class: 'raw mono', text: str(r.stdout) })));
      if (str(r.stderr).trim()) out.appendChild(h('details', { class: 'arg-long', open: bad }, h('summary', {}, h('span', { text: '错误输出' })), h('pre', { class: 'raw mono', text: str(r.stderr) })));
      if (r.payload) out.appendChild(h('details', { class: 'arg-long' }, h('summary', {}, h('span', { text: '交给它的情况（标准输入里的 JSON）' })), h('pre', { class: 'raw mono', text: JSON.stringify(r.payload, null, 2) })));
      return out;
    }

    function form(rule) {
      var isNew = !rule;
      rule = rule || { id: '', name: '', event: 'pre_tool', match: '', command: '', timeout: 30, required: false, enabled: true };
      var name = h('input', { type: 'text', value: isNew ? '' : rule.name, maxlength: '60', placeholder: '例如 写文件前检查', autocomplete: 'off' });
      var ev = h('select', { 'aria-label': '时机' });
      st.events.forEach(function (e) { ev.appendChild(h('option', { value: e.id, text: e.name })); });
      ev.value = rule.event;
      var evHelp = h('span', { class: 'field-help' });
      var match = h('input', { type: 'text', class: 'mono', value: rule.match, maxlength: '200', autocomplete: 'off', spellcheck: 'false' });
      var matchHelp = h('span', { class: 'field-help' });
      var matchField = h('label', { class: 'field' }, h('span', { class: 'field-label', text: '只管哪些' }), match, matchHelp);
      var cmd = h('textarea', { class: 'mono', rows: 3, value: hookCommandText(rule.command), spellcheck: 'false', autocomplete: 'off',
        placeholder: '例如 python3 ~/hooks/check.py' });
      var timeout = h('input', { type: 'number', min: '1', max: '300', step: '1', value: String(rule.timeout || 30), 'aria-label': '最长等多久（秒）' });
      var req = h('input', { type: 'checkbox', checked: !!rule.required });
      var reqRow = h('label', { class: 'check' }, req, h('span', { text: '钩子自己出错或超时，也拦下' }));
      function sync() {
        var e = st.eventById[ev.value] || {};
        evHelp.textContent = e.can ? '能做的：' + e.can + '。' : '';
        matchField.hidden = !e.match;
        matchHelp.textContent = e.match_hint || '';
        reqRow.hidden = e.kind !== 'gate';
      }
      ev.addEventListener('change', sync);
      sync();
      // 新加的时候可以从现成的例子开始：选一个，下面几项就填好了，还能接着改
      var preset = null, presetHelp = h('span', { class: 'field-help' });
      if (isNew && st.examples.length) {
        preset = h('select', { 'aria-label': '从例子开始' }, h('option', { value: '', text: '不用例子，自己写' }));
        st.examples.forEach(function (x, i) { preset.appendChild(h('option', { value: String(i), text: x.name })); });
        preset.addEventListener('change', function () {
          var x = st.examples[Number(preset.value)];
          presetHelp.textContent = preset.value !== '' && x ? x.about : '';
          if (preset.value === '' || !x) return;
          name.value = x.name; ev.value = x.event; match.value = x.match; cmd.value = x.command; req.checked = x.required;
          sync();
        });
      }
      function read() {
        var c = parseHookCommand(cmd.value);
        if (c.error) throw new Error(c.error);
        var e = st.eventById[ev.value] || {};
        var t = Number(timeout.value);
        if (!(t >= 1 && t <= 300)) throw new Error('最长等多久：填 1 到 300 之间的秒数。');
        return { id: rule.id, name: name.value.trim() || e.name, event: ev.value, match: e.match ? match.value.trim() : '', command: c.command,
                 timeout: t, required: e.kind === 'gate' && req.checked, enabled: rule.enabled !== false };
      }
      var out = h('div', { class: 'hook-test-slot' }, testOut(tests['*']));
      var f = inlineForm([
        preset ? h('label', { class: 'field' }, h('span', { class: 'field-label', text: '从例子开始' }), preset, presetHelp) : null,
        field('名字', name),
        h('label', { class: 'field' }, h('span', { class: 'field-label', text: '时机' }), ev, evHelp),
        matchField,
        field('命令', cmd, '像在终端里敲的那样写。这次的情况会写成 JSON 从标准输入交给它。退出码 2 是拦下，错误输出里的话就是原因；其他情况照常放行。'),
        field('最长等多久（秒）', timeout),
        reqRow
      ], isNew ? '添加' : '保存', function () {
        var r = read();
        var rules = isNew ? st.rules.concat([r]) : st.rules.map(function (x) { return x.id === rule.id ? r : x; });
        return save(rules, st.enabled).then(function () {
          editing = null; delete tests['*'];
          draw();
          toast(isNew ? '加上了。' + (st.enabled ? '' : '钩子总开关还关着，打开才会运行。') : '已保存。', 'info');
        });
      });
      f.classList.add('hook-form');
      var actions = f.querySelector('.form-actions');
      actions.appendChild(h('button', { class: 'btn', type: 'button', text: '试一下', on: { click: function () {
        var r = read();
        return api('POST', '/api/hooks/test', { rule: hookRuleBody(r) }).then(function (res) {
          tests['*'] = res; clear(out); out.appendChild(testOut(res));
        });
      } } }));
      actions.appendChild(h('button', { class: 'btn btn-ghost', type: 'button', text: '取消', on: { click: function () { editing = null; delete tests['*']; draw(); } } }));
      f.appendChild(out);
      return f;
    }

    function row(r) {
      var last = hookLastText(r.last);
      var on = h('input', { type: 'checkbox', checked: r.enabled, 'aria-label': '启用「' + r.name + '」' });
      on.addEventListener('change', guard(function () {
        var want = on.checked;
        return save(st.rules.map(function (x) { return x.id === r.id ? Object.assign({}, x, { enabled: want }) : x; }), st.enabled)
          .then(null, function (e) { on.checked = !want; throw e; });
      }));
      var li = h('li', { class: 'hook-row' + (r.enabled && st.enabled ? '' : ' is-off') },
        h('div', { class: 'hook-main' },
          h('label', { class: 'hook-on' }, on),
          h('div', { class: 'hook-text' },
            h('div', { class: 'hook-title' }, h('span', { class: 'hook-name', text: r.name }),
              h('span', { class: 'hook-when', text: hookWhenText(r, st.eventById) }),
              r.required ? h('span', { class: 'hook-tag', text: '出错也拦下' }) : null),
            h('div', { class: 'hook-cmd mono', text: clip(hookCommandText(r.command), 160) }),
            h('div', { class: 'hook-last tone-' + last.tone, text: '最近一次：' + last.text })),
          h('div', { class: 'hook-acts' },
            h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '试一下', on: { click: function () {
              return api('POST', '/api/hooks/test', { id: r.id }).then(function (res) { tests[r.id] = res; draw(); });
            } } }),
            h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '改', on: { click: function () { editing = r.id; delete tests['*']; draw(); } } }),
            h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删除',
              on: { click: confirmThen('删掉钩子「' + r.name + '」？', function () {
                return save(st.rules.filter(function (x) { return x.id !== r.id; }), st.enabled).then(function () { delete tests[r.id]; toast('删掉了。', 'info'); });
              }) } }))));
      if (tests[r.id]) li.appendChild(testOut(tests[r.id]));
      if (editing === r.id) li.appendChild(form(r));
      return li;
    }

    function draw() {
      clear(box);
      if (!st) return;
      var master = h('input', { type: 'checkbox', checked: st.enabled });
      master.addEventListener('change', guard(function () {
        var want = master.checked;
        return save(st.rules, want).then(function () { toast(want ? '钩子打开了。' : '钩子全部停用了。', 'info'); },
          function (e) { master.checked = !want; throw e; });
      }));
      box.appendChild(h('label', { class: 'check' }, master, h('span', { text: '运行钩子' })));
      box.appendChild(h('p', { class: 'hook-warn', role: 'note', text: '钩子是在这台电脑上、以你的身份运行的命令。只加你看得懂、信得过的。' }));
      if (st.problems.length) {
        box.appendChild(h('div', { class: 'feature-off', role: 'alert' },
          h('span', { class: 'feature-off-text', text: '设置文件里有 ' + st.problems.length + ' 条写得不对，没有生效：' }),
          st.problems.map(function (x) { return h('span', { class: 'feature-off-fallback', text: x }); })));
      }
      if (st.rules.length) {
        var ul = h('ul', { class: 'hook-list' });
        st.rules.forEach(function (r) { ul.appendChild(row(r)); });
        box.appendChild(ul);
      } else if (editing !== '') {
        box.appendChild(emptyRow('还没有钩子。'));
      }
      if (editing === '') box.appendChild(form(null));
      else if (editing === null) {
        box.appendChild(h('div', { class: 'form-actions' }, h('button', { class: 'btn', type: 'button', text: '添加钩子',
          disabled: st.rules.length >= 50, on: { click: function () { editing = ''; delete tests['*']; draw(); } } })));
      }
      box.appendChild(h('p', { class: 'field-help hook-foot' },
        '写法和例子在程序文件夹的 docs/钩子.md。', st.logFile ? h('span', {}, '运行记录：', h('span', { class: 'mono', text: st.logFile })) : null));
    }

    load().then(null, report);
    return sec;
  }

  var BUSY_MODES = [
    { id: 'queue', label: '排队（推荐）', desc: '等它把这一轮做完，再按顺序处理你后面说的。前一句的回答不受影响。要打断，先点停止。' },
    { id: 'steer', label: '插话', desc: '不打断：等它做完手上这一步，就把你说的告诉它，它接着做时会照着调整。这一轮后面没有别的步骤了，就排到下一轮。' },
    { id: 'interrupt', label: '打断', desc: '停下正在做的，马上按你新说的来。还没执行的步骤和等批准的卡片会作废。' }
  ];

  /** 一个上限的选项：0、没填、写得不对都是"不限"（和后端 context.limit_of 一个意思）。 */
  function limitValue(v) { var n = Number(v); return isFinite(n) && n > 0 ? n : 0; }

  /** 下拉框里的选项：固定的几档；用户在 settings.json 里写了别的数，也给它一档，不悄悄改掉。 */
  function limitChoices(base, cur, unit) {
    var list = base.slice();
    if (cur && list.indexOf(cur) < 0) { list.push(cur); list.sort(function (a, b) { return a - b; }); }
    return [{ value: 0, text: '不限（推荐）' }].concat(list.map(function (n) { return { value: n, text: n + ' ' + unit }; }));
  }

  /** 设置页"一口气做多久"：连续做多少步、跑多久之后停下来问要不要继续（版本 33：默认都不限）。改了立刻保存。 */
  function limitsSection(budgets, browser, subagents, desktop, locked, tools) {
    var sec = section('一口气做多久', '助手和各分组默认持续处理。连续出错、反复做同一步却没有进展，或达到你设置的上限时会保留进度。你也可以随时点停止。');
    function pick(label, cur, choices, save, help) {
      var sel = h('select', { 'aria-label': label }, choices.map(function (c) { return h('option', { value: String(c.value), text: c.text }); }));
      sel.value = String(cur);
      sel.addEventListener('change', guard(function () {
        var v = Number(sel.value);
        return save(v).then(function () { cur = v; toast('已保存。', 'info'); },
          function (e) { sel.value = String(cur); throw e; });
      }));
      return field(label, sel, help);
    }
    var steps = limitValue(budgets.max_steps), mins = limitValue(budgets.max_minutes);
    if (desktop && typeof desktop === 'object') {
      var nativeOn = h('input', { type: 'checkbox', checked: desktop.enabled !== false });
      nativeOn.addEventListener('change', guard(function () {
        var value = nativeOn.checked;
        return api('POST', '/api/settings', { desktop: { enabled: value } }).then(function () {
          toast(value ? '已允许使用本机桌面组件。' : '已关闭桌面操作。', 'info');
        }, function (e) { nativeOn.checked = !value; throw e; });
      }));
      var nativeLabel = h('label', { class: 'check' }, nativeOn, ' 允许 Windows 桌面操作和本机 Word、Excel 自动化');
      if (isLocked(locked, 'desktop.enabled')) {
        nativeOn.disabled = true;
        nativeLabel.appendChild(h('span', { class: 'locked-note is-inline' }, icon('lock', 12), '由公司统一设置'));
      }
      sec.appendChild(nativeLabel);
    }
    if (subagents && typeof subagents === 'object') {
      var split = h('input', { type: 'checkbox', checked: subagents.auto_split !== false });
      split.addEventListener('change', guard(function () {
        var value = split.checked;
        return api('POST', '/api/settings', { subagents: { auto_split: value } }).then(function () {
          toast(value ? '已开启自动分组。' : '已关闭自动分组。', 'info');
        }, function (e) { split.checked = !value; throw e; });
      }));
      sec.appendChild(h('label', { class: 'check' }, split, ' 自动分组阅读多份附件或分析多条记录'));
      sec.appendChild(pick('附件分工策略', subagents.strategy === 'groups' ? 1 : 0,
        [{ value: 0, text: '自动选择（推荐）' }, { value: 1, text: '优先分组' }],
        function (v) { return api('POST', '/api/settings', { subagents: { strategy: v ? 'groups' : 'adaptive' } }); },
        '开启自动分组后，简单的小批附件由当前助手一起读。较大或复杂的材料交给子任务分组核对。'));
      var par = Math.min(16, Math.floor(limitValue(subagents.max_parallel) || 3));
      var groups = limitChoices([1, 2, 3, 4, 6, 8], par, '组').slice(1);
      sec.appendChild(pick('同时运行的子任务上限', par, groups,
        function (v) { return api('POST', '/api/settings', { subagents: { max_parallel: v } }); },
        '默认 3 组。独立的附件和按序号粘贴的多条记录可以自动分组。选 1 组时不自动拆分。关闭后仍可明确要求助手分工。'));
      var subSteps = Math.floor(limitValue(budgets.sub_agent_steps));
      sec.appendChild(pick('每组一次最多做多少步', subSteps, limitChoices([5, 10, 20, 40, 80], subSteps, '步'),
        function (v) { return api('POST', '/api/settings', { budgets: { sub_agent_steps: v } }); },
        '默认不限。长文和多页扫描件会接着读，无需逐批确认。手动设置上限后，到达上限会保留进度，输入“继续”可接着处理未完成的组。'));
    }
    if (tools && tools.max_parallel != null) {
      var width = Math.max(1, Math.min(10, Math.floor(limitValue(tools.max_parallel) || 1)));
      sec.appendChild(pick('同一批最多同时读几份', width, limitChoices([1, 2, 4, 6, 8, 10], width, '份').slice(1),
        function (v) { return api('POST', '/api/settings', { tools: { max_parallel: v } }); },
        '只影响当前助手读取不同的本地文件。选 1 份可逐个读取。写入和需要批准的操作仍按顺序执行。'));
    }
    sec.appendChild(pick('连续做多少步后停下来问我', steps, limitChoices([40, 100, 200], steps, '步'),
      function (v) { return api('POST', '/api/settings', { budgets: { max_steps: v } }); }));
    sec.appendChild(pick('一次最多做多久', mins, limitChoices([30, 120], mins, '分钟'),
      function (v) { return api('POST', '/api/settings', { budgets: { max_minutes: v } }); }, '等你批准、等你回答的时间不算。'));
    var reconnect = Math.floor(limitValue(budgets.reconnect_seconds));
    var durations = limitChoices([30, 120, 300, 1800, 3600], reconnect, '秒');
    durations[0].text = '关闭';
    sec.appendChild(pick('模型掉线后自动重连多久', reconnect, durations,
      function (v) { return api('POST', '/api/settings', { budgets: { reconnect_seconds: v } }); },
      '已有操作进度或服务明确指定重试时间时，默认额外尝试 30 分钟。只重试未完成的模型回复，已执行的桌面动作不会重做。'));
    if (browser && typeof browser === 'object') {
      var acts = limitValue(browser.max_actions);
      sec.appendChild(pick('一次最多在网页上点、填多少下', acts, limitChoices([40, 100], acts, '下'),
        function (v) { return api('POST', '/api/settings', { browser: { max_actions: v } }); }));
    }
    return sec;
  }

  /** 「公司自己的网址」一行一个：整理成列表（去空行、去重、小写）。 */
  function hostLines(text) {
    var out = [];
    String(text || '').split(/[\n,，;；\s]+/).forEach(function (x) {
      x = x.trim().toLowerCase();
      if (x && out.indexOf(x) < 0) out.push(x);
    });
    return out;
  }

  /** 设置页「资料不外传」（版本 33，agent/egress.py）。默认开着；关掉要再点一次确认。outside：地址在公司外面的模型名。 */
  function privacySection(p, outside) {
    p = p && typeof p === 'object' ? p : {};
    var sec = section('资料不外传', '开着的时候：文件、附件、资料库的内容只发给公司里面的模型；联网搜索只发搜索词，'
      + '夹带了文件原话的不发；不能往公司外面的网页传文件、填文件里的原话；助手写的脚本只能连公司里面的地址。');
    var on = p.keep_inside !== false;
    var box = h('input', { type: 'checkbox', checked: on, 'aria-label': '资料不外传' });
    var warn = h('p', { class: 'field-help', role: 'note', hidden: on,
      text: '现在是关着的：对话里的文件内容可能被发到公司外面的模型和网站。' });
    box.addEventListener('change', guard(function () {
      var want = box.checked;
      if (!want && !window.confirm('关掉以后，文件、资料库的内容可以被发到公司外面的模型和网站。确定关掉吗？')) { box.checked = true; return; }
      return api('POST', '/api/settings', { privacy: { keep_inside: want } }).then(function () {
        warn.hidden = want;
        toast(want ? '开着了：资料只在公司里面用。' : '关掉了。', 'info');
      }, function (e) { box.checked = !want; throw e; });
    }));
    sec.appendChild(h('label', { class: 'radio' }, box, h('span', { class: 'radio-text' },
      h('span', { class: 'radio-label', text: '资料不外传' }),
      h('span', { class: 'radio-desc', text: '内网地址、本机都算公司里面。公司自己的系统如果用的是公网域名，写在下面。' }))));
    sec.appendChild(warn);
    if (outside && outside.length) {
      sec.appendChild(h('p', { class: 'field-help', role: 'note',
        text: '这' + (outside.length > 1 ? '几' : '') + '个模型的地址在公司外面，开着的时候不用：' + outside.join('、') }));
    }
    var ta = h('textarea', { rows: 3, placeholder: '一行一个，例如\noa.example.com\n*.example.com', 'aria-label': '公司自己的网址' });
    ta.value = (Array.isArray(p.inside_hosts) ? p.inside_hosts : []).join('\n');
    sec.appendChild(inlineForm([field('公司自己的网址', ta, '这些网址算公司里面：上面的模型、网页可以收到资料。')], '保存', function () {
      return api('POST', '/api/settings', { privacy: { inside_hosts: hostLines(ta.value) } }).then(function (r) {
        var saved = r && r.config && r.config.privacy && r.config.privacy.inside_hosts;
        if (Array.isArray(saved)) ta.value = saved.join('\n');
        toast('存好了。', 'info');
      });
    }));
    return sec;
  }

  /** 设置页"它正在做的时候，你又说了一句"：排队还是打断（docs/进度和排队.md）。改了立刻保存。 */
  function busyInputSection(conf) {
    var sec = section('它正在做的时候，你又说了一句', '选了排队也能临时改：排着的那一条旁边有"插一句"和"现在就说"。');
    var cur = busyMode(conf.busy_input);
    var radios = h('div', { class: 'radios', role: 'radiogroup', 'aria-label': '正在做的时候又发了一句' });
    BUSY_MODES.forEach(function (m) {
      var r = h('input', { type: 'radio', name: 'busy_input', value: m.id, checked: cur === m.id });
      r.addEventListener('change', guard(function () {
        if (!r.checked) return;
        return api('POST', '/api/settings', { chat: { busy_input: m.id } }).then(function () {
          cur = m.id; S.busyInput = m.id; markDirty('task');
          toast(m.id === 'queue' ? '改成排队了。' : m.id === 'steer' ? '改成插话了。' : '改成打断了。', 'info');
        }, function (e) {
          var back = sec.querySelector('input[value="' + cur + '"]');
          if (back) back.checked = true;
          throw e;
        });
      }));
      radios.appendChild(h('label', { class: 'radio' }, r, h('span', { class: 'radio-text' },
        h('span', { class: 'radio-label', text: m.label }), h('span', { class: 'radio-desc', text: m.desc }))));
    });
    sec.appendChild(radios);
    return sec;
  }

  /** 设置页"对我的要求"：对所有对话生效的一段话（说话风格、规矩）。按文件夹的要求在下面"当前文件夹"里。 */
  function instructionsSection(conf) {
    var sec = section('对我的要求', '写在这里的话，每个对话我都会照着做。例如：回答简短一点；金额一律用加元；表格里日期写成 2026-01-31。只对某个文件夹的要求，写在下面“当前文件夹”里。');
    var saved = str(conf.instructions);
    var ta = h('textarea', { rows: 4, maxlength: '2000', value: saved, 'aria-label': '对所有对话的要求', placeholder: '空着就是没有额外要求' });
    sec.appendChild(inlineForm([field('要求（最多 2000 字）', ta)], '保存', function () {
      var v = String(ta.value || '').trim();
      return api('POST', '/api/settings', { instructions: v }).then(function () {
        saved = v;
        toast(v ? '记下了，新的一轮对话开始照着做。' : '已清空。', 'info');
      });
    }));
    return sec;
  }

  /** 设置页"通知"：做完了、等你处理时弹一条系统通知。只在页面不在眼前时弹。开关记在这台电脑的浏览器里。 */
  function notifySection() {
    var sec = section('通知', '我做完了、或者停下来等你批准和回答时，弹一条系统通知。你正看着这个对话时不弹。');
    var can = typeof Notification !== 'undefined';
    var cb = h('input', { type: 'checkbox', 'aria-label': '做完了、等我处理时通知我', disabled: !can });
    var hint = h('p', { class: 'field-help', role: 'status' });
    function draw() {
      cb.checked = notifyOn();
      hint.textContent = !can ? '这个浏览器不支持系统通知。'
        : Notification.permission === 'denied' ? '浏览器里把这个页面的通知禁掉了。要用的话，先在浏览器的网站设置里允许通知。'
        : cb.checked ? '开着。' : '';
    }
    cb.addEventListener('change', guard(function () {
      if (!cb.checked) { try { window.localStorage.setItem('ca.notify', '0'); } catch (e) {} draw(); return; }
      var ask = Notification.permission === 'granted' ? Promise.resolve('granted') : Promise.resolve(Notification.requestPermission());
      return ask.then(function (p) {
        try { window.localStorage.setItem('ca.notify', p === 'granted' ? '1' : '0'); } catch (e) {}
        draw();
        if (p === 'granted') { try { new Notification('通知开了', { body: '以后做完了、等你处理时会这样提醒你。' }); } catch (e) {} }
      });
    }));
    sec.appendChild(h('label', { class: 'check' }, cb, h('span', { text: '做完了、等我处理时通知我' })));
    sec.appendChild(hint);
    draw();
    return sec;
  }

  var WEB_PROVIDERS = [
    { id: 'auto', label: '自动（填了自建地址用自建的，否则 DuckDuckGo）' },
    { id: 'duckduckgo', label: 'DuckDuckGo（不用钥匙）' },
    { id: 'searxng', label: '公司自建的搜索服务（SearXNG）' },
    { id: 'tavily', label: 'Tavily（要钥匙）' },
    { id: 'brave', label: 'Brave（要钥匙）' }
  ];

  /** 设置页"所在地"：填了就用填的；空着时按电脑时区推断，推断的结果写在下面。 */
  function locationSection(conf) {
    var sec = section('所在地', '查天气、看附近、算时差这类事要用。空着时按这台电脑的时区推断。');
    var saved = str(conf.user_location);
    var inp = h('input', { type: 'text', value: saved, maxlength: '40', placeholder: '例如 多伦多', 'aria-label': '所在城市',
      autocomplete: 'off', spellcheck: 'false' });
    var hint = h('p', { class: 'field-help', role: 'status' });
    function drawHint() {
      return api('GET', '/api/location').then(function (w) {
        w = w || {};
        var tz = w.tz ? w.tz + '，UTC' + str(w.offset) : 'UTC' + str(w.offset);
        var guess = w.region ? w.region + (w.city ? '，最可能是' + (/^[\x00-\x7f]/.test(w.city) ? ' ' : '') + w.city : '（具体城市不知道）') : '看不出在哪';
        hint.textContent = (w.setting ? '现在用的是你填的。' : '现在按电脑时区推断：' + guess + '。') + '电脑时区：' + tz + '。';
      }, function () { hint.textContent = ''; });
    }
    function save() {
      var v = String(inp.value || '').replace(/\s+/g, ' ').trim();
      if (v === saved) return;
      return api('POST', '/api/settings', { user_location: v }).then(function () {
        saved = v;
        inp.value = v;
        toast(v ? '记下了：你在' + v + '。' : '已清空，以后按电脑时区推断。', 'info');
        return drawHint();
      });
    }
    inp.addEventListener('change', guard(save));
    inp.addEventListener('keydown', guard(function (e) {
      if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); inp.blur(); }
    }));
    sec.appendChild(h('div', { class: 'field loc-field' }, inp, hint));
    drawHint();
    return sec;
  }

  /** 设置页"操作网页"：开关、允许的网站名单、关闭浏览器。每一项改了立刻保存。 */
  function browserSection(conf) {
    var st = { enabled: conf.enabled !== false, view: conf.view === 'window' || conf.view === 'own' ? conf.view : 'panel',
               domains: (Array.isArray(conf.allowed_domains) ? conf.allowed_domains : []).map(str).filter(Boolean) };
    var sec = section('操作网页', 'Agent 打开网页、填表、点按钮，你可以在对话右边的网页面板里看着它做，也可以自己操作。提交、删除、付款之前会先问你；全放行下不弹确认（你说了才提交、才删），只有付款、转账仍然先问。');
    var off = h('div', { class: 'feature-off', role: 'note' });
    function drawOff() {
      clear(off);
      var g = gate('browser');
      off.hidden = g.ok || !g.reason;
      if (!off.hidden) {
        off.appendChild(h('span', { class: 'feature-off-text', text: g.reason }));
        if (g.fallback) off.appendChild(h('span', { class: 'feature-off-fallback', text: g.fallback }));
      }
    }
    drawOff();
    sec.appendChild(off);

    function save(undo) {
      var b = { enabled: st.enabled, allowed_domains: st.domains.slice() };
      return api('POST', '/api/settings', { browser: b }).then(function () {
        return loadCaps().then(drawOff, drawOff);
      }, function (e) { undo(); throw e; });
    }

    var onBox = h('input', { type: 'checkbox', checked: st.enabled });
    onBox.addEventListener('change', guard(function () {
      var prev = st.enabled;
      st.enabled = onBox.checked;
      return save(function () { st.enabled = prev; onBox.checked = prev; }).then(function () {
        toast(st.enabled ? '已允许 Agent 操作网页。' : '已关掉操作网页。', 'info');
      });
    }));
    sec.appendChild(h('label', { class: 'check' }, onBox, h('span', { text: '允许 Agent 操作网页' })));

    // 网页在哪儿显示（docs/操控电脑.md 第 9 节）：换了要重开浏览器，登录状态留着
    var VIEWS = [{ id: 'panel', label: '程序里的网页面板', desc: '不另开浏览器窗口。在对话右边看，也可以直接在面板里点、打字。' },
                 { id: 'window', label: '单独的浏览器窗口', desc: '像以前那样另开一个看得见的 Chrome 窗口；面板里同步显示。' },
                 { id: 'own', label: '你自己的 Chrome', desc: '用你已经登录的账号（公司 OA、邮箱等）。要装一个扩展；只能去下面单独列的网站，每次提交都先问你。' }];
    var vr = h('div', { class: 'radios', role: 'radiogroup', 'aria-label': '网页显示在哪里' });
    VIEWS.forEach(function (m) {
      var r = h('input', { type: 'radio', name: 'browser_view', value: m.id, checked: st.view === m.id,
        on: { change: guard(function () {
          var prev = st.view;
          st.view = m.id;
          return api('POST', '/api/settings', { browser: { view: m.id } }).then(function () {
            S.browserView = m.id === 'own' ? 'own' : '';
            ownBox.hidden = m.id !== 'own';
            if (m.id === 'own') drawOwn();
            toast(m.id === 'panel' ? '以后网页显示在程序里的面板中。' : m.id === 'own' ? '以后在你自己的 Chrome 里操作。' : '以后另开一个浏览器窗口。', 'info');
          }, function (e) {
            st.view = prev;
            var back = vr.querySelector('input[value="' + prev + '"]');
            if (back) back.checked = true;
            throw e;
          });
        }) } });
      vr.appendChild(h('label', { class: 'radio' }, r, h('span', { class: 'radio-text' },
        h('span', { class: 'radio-label', text: m.label }), h('span', { class: 'radio-desc', text: m.desc }))));
    });
    sec.appendChild(h('div', { class: 'kv-caption', text: '网页显示在' }));
    sec.appendChild(vr);
    var ownBox = ownChromeBox();
    var drawOwn = ownBox.draw;
    ownBox.hidden = st.view !== 'own';
    if (st.view === 'own') drawOwn();
    sec.appendChild(ownBox);

    sec.appendChild(h('div', { class: 'kv-caption', text: '允许的网站' }));
    sec.appendChild(h('p', { class: 'field-help domain-help', text: '名单里的网站打开时不再问你，子域名也算（填 example.com，a.example.com 也算）。在页面上的提交、删除照样会问。' }));
    var listBox = h('ul', { class: 'domain-list' });
    function drawList() {
      clear(listBox);
      if (!st.domains.length) listBox.appendChild(h('li', { class: 'domain-empty', text: '还没有。打开不在名单里的网站时会先问你，在批准卡片上点「以后都允许这个网站」也会加到这里。' }));
      st.domains.forEach(function (dmn) {
        listBox.appendChild(h('li', { class: 'domain-row' },
          h('span', { class: 'mono domain-name', text: dmn }),
          h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删除', 'aria-label': '从名单里删除 ' + dmn,
            on: { click: function () {
              var prev = st.domains.slice();
              st.domains = st.domains.filter(function (x) { return x !== dmn; });
              drawList();
              return save(function () { st.domains = prev; drawList(); });
            } } })));
      });
    }
    drawList();
    sec.appendChild(listBox);

    var inp = h('input', { type: 'text', class: 'mono', placeholder: 'oa.example.com', 'aria-label': '要允许的网站',
      autocomplete: 'off', spellcheck: 'false' });
    var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
    function add() {
      var r = addDomain(st.domains, inp.value);
      err.hidden = !r.error;
      err.textContent = r.error;
      inp.setAttribute('aria-invalid', r.error ? 'true' : 'false');
      if (r.error) { inp.focus(); return; }
      var prev = st.domains.slice();
      st.domains = r.list;
      inp.value = '';
      drawList();
      return save(function () { st.domains = prev; drawList(); });
    }
    inp.addEventListener('keydown', guard(function (e) {
      if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); return add(); }
    }));
    inp.addEventListener('input', function () { if (!err.hidden) { err.hidden = true; inp.setAttribute('aria-invalid', 'false'); } });
    sec.appendChild(h('div', { class: 'domain-add' }, inp,
      h('button', { class: 'btn', type: 'button', text: '添加', on: { click: add } })));
    sec.appendChild(err);

    sec.appendChild(h('div', { class: 'form-actions browser-actions' },
      h('button', { class: 'btn btn-ghost', type: 'button', text: '关闭浏览器', title: '关掉 Agent 用的浏览器。登录状态会留着',
        on: { click: function (ev) {
          var b = ev.currentTarget;
          b.disabled = true;
          return api('POST', '/api/browser/close').then(function () {
            b.disabled = false;
            toast('浏览器已关闭。', 'info');
          }, function (e) { b.disabled = false; throw e; });
        } } })));
    return sec;
  }

  /** 版本 30：用你自己的 Chrome。连没连上、怎么装扩展、配对码、只允许去的网站。 */
  function ownChromeBox() {
    var box = h('div', { class: 'own-chrome' });
    var stateLine = h('p', { class: 'own-state', role: 'status' });
    var steps = h('ol', { class: 'own-steps' });
    var codeBox = h('code', { class: 'own-code mono' });
    var codeErr = h('p', { class: 'form-error', role: 'alert', hidden: true });
    var blockedNote = h('p', { class: 'field-help own-blocked', hidden: true });
    var sites = [];
    var listBox = h('ul', { class: 'domain-list' });
    var data = null, timer = null;

    function line(text, kind) {
      clear(stateLine);
      stateLine.appendChild(h('span', { class: 'own-dot own-dot-' + kind, 'aria-hidden': 'true' }));
      stateLine.appendChild(h('span', { text: text }));
    }
    function draw() {
      return api('GET', '/api/browser/own').then(function (d) {
        data = d || {};
        sites = (data.sites || []).slice();
        if (!data.running) line('本机中转没有起来：' + (data.error || '刚切换过来，稍等一下'), 'err');
        else if (data.connected) line('已连上你的 Chrome' + (data.browser ? '（' + data.browser + (data.extension ? '，扩展 ' + data.extension : '') + '）' : '') +
          (data.tabs ? '，「助手」组里有 ' + data.tabs + ' 个标签页' : ''), 'ok');
        else line('还没连上你的 Chrome。' + (data.refused ? data.refused + '。' : '照下面的步骤装扩展、贴配对码。'), 'wait');
        // 版本 31：扩展拦下过去名单以外的跳转时，说一声是哪个网站（想让它去，就加进下面的名单）
        blockedNote.hidden = !(data.connected && data.blocked);
        blockedNote.textContent = data.blocked ? '最近拦下了一次去 ' + data.blocked + ' 的跳转：它不在下面的名单里。' : '';
        clear(steps);
        [['打开 Chrome，地址栏输入 ', h('span', { class: 'mono', text: 'chrome://extensions' }), '，打开右上角的“开发者模式”。'],
         ['点“加载已解压的扩展程序”，选这个文件夹：', h('span', { class: 'mono own-folder', text: data.folder || 'CompanyAgent/chrome-extension' })],
         ['点 Chrome 右上角拼图图标里的“本机办公助手”，把下面的配对码贴进去，点“保存并连接”。'],
         ['在下面加上允许它去的网站。它开的标签页都在 Chrome 里一个叫「助手」的标签组里；把标签页拖出这一组，它就碰不到了。'],
         ['程序更新以后，回到 ', h('span', { class: 'mono', text: 'chrome://extensions' }), ' 点这个扩展的“重新加载”（旧的扩展连不上）。']]
          .forEach(function (parts) { steps.appendChild(h('li', {}, parts.map(function (x) { return typeof x === 'string' ? document.createTextNode(x) : x; }))); });
        codeBox.textContent = data.code || '';
        drawList();
      }, function (e) { line('读不到状态：' + ((e && e.message) || '出错了'), 'err'); });
    }
    function drawList() {
      clear(listBox);
      if (!sites.length) listBox.appendChild(h('li', { class: 'domain-empty', text: '还没有。名单是空的时候，它在你的 Chrome 里哪个网站都不去。' }));
      sites.forEach(function (dmn) {
        listBox.appendChild(h('li', { class: 'domain-row' },
          h('span', { class: 'mono domain-name', text: dmn }),
          h('button', { class: 'btn btn-ghost btn-sm btn-danger-text', type: 'button', text: '删除', 'aria-label': '从名单里删除 ' + dmn,
            on: { click: function () {
              var prev = sites.slice();
              sites = sites.filter(function (x) { return x !== dmn; });
              drawList();
              return saveSites(function () { sites = prev; drawList(); });
            } } })));
      });
    }
    function saveSites(undo) {
      return api('POST', '/api/settings', { browser: { own: { sites: sites.slice() } } }).then(null, function (e) { undo(); throw e; });
    }
    var inp = h('input', { type: 'text', class: 'mono', placeholder: 'oa.example.com', 'aria-label': '允许在你的 Chrome 里去的网站',
      autocomplete: 'off', spellcheck: 'false' });
    var err = h('p', { class: 'form-error', role: 'alert', hidden: true });
    function add() {
      var r = addDomain(sites, inp.value);
      err.hidden = !r.error;
      err.textContent = r.error;
      inp.setAttribute('aria-invalid', r.error ? 'true' : 'false');
      if (r.error) { inp.focus(); return; }
      var prev = sites.slice();
      sites = r.list;
      inp.value = '';
      drawList();
      return saveSites(function () { sites = prev; drawList(); }).then(null, function (e) {
        err.hidden = false; err.textContent = (e && e.message) || '没保存成'; throw e;
      });
    }
    inp.addEventListener('keydown', guard(function (e) {
      if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); return add(); }
    }));

    box.appendChild(h('div', { class: 'kv-caption', text: '你自己的 Chrome' }));
    box.appendChild(stateLine);
    box.appendChild(blockedNote);
    box.appendChild(steps);
    box.appendChild(h('div', { class: 'own-code-row' }, codeBox,
      h('button', { class: 'btn btn-sm', type: 'button', text: '复制配对码', on: { click: function () {
        var t = codeBox.textContent;
        return copyText(t).then(function () { toast('已复制配对码。贴到 Chrome 扩展里。', 'info'); });
      } } }),
      h('button', { class: 'btn btn-ghost btn-sm', type: 'button', text: '换一个配对码', title: '旧的立刻作废，扩展要重新贴',
        on: { click: function () {
          return api('POST', '/api/browser/own/renew').then(function () { toast('已换了配对码，旧的作废了。', 'info'); return draw(); });
        } } })));
    box.appendChild(h('p', { class: 'field-help', text: '配对码相当于密码：谁有它，谁就能让助手在装了扩展的 Chrome 里操作。别发给别人。' }));
    box.appendChild(codeErr);
    box.appendChild(h('div', { class: 'kv-caption', text: '只允许去这些网站' }));
    box.appendChild(h('p', { class: 'field-help domain-help', text: '和上面“允许的网站”分开：在你自己的 Chrome 里，名单以外的网站它不打开、不看、不操作。子域名也算。在网页上提交、发送、上传，不管批准方式是什么都会先问你。' }));
    box.appendChild(listBox);
    box.appendChild(h('div', { class: 'domain-add' }, inp, h('button', { class: 'btn', type: 'button', text: '添加', on: { click: add } })));
    box.appendChild(err);
    box.draw = function () {
      clearInterval(timer);
      timer = setInterval(function () { if (!document.body.contains(box)) { clearInterval(timer); return; } if (!box.hidden) draw(); }, 4000);
      return draw();
    };
    return box;
  }

  /** 设置 → 高级 → 模型能力：每个模型一行；检测到更大的上下文时提示；重新检测；各功能的状态。 */
  function capsSection() {
    var sec = section('模型能力', '接了几个模型，各自能做什么。功能能不能用由这里决定：有一个模型够格就能用。');
    var box = h('div', { class: 'caps-box' });
    var probing = false;
    var btn = h('button', { class: 'btn', type: 'button', text: '重新检测' });
    btn.addEventListener('click', guard(function () {
      if (probing) return;
      probing = true;
      btn.disabled = true;
      btn.textContent = '正在检测…';
      return api('POST', '/api/capabilities/probe').then(function (d) {
        var c = normalizeCaps(d);
        if (c) S.caps = c;
        done();
        toast('检测完了。', 'info');
      }, function (e) { done(); throw e; });
      function done() { probing = false; btn.disabled = false; btn.textContent = '重新检测'; draw(); }
    }));
    function cell(c) {
      return h('td', { class: 'cap-cell cap-' + (c.value === '是' ? 'yes' : c.value === '否' ? 'no' : 'unknown') },
        h('span', { class: 'cap-val', text: c.value }), c.source ? h('span', { class: 'cap-src', text: c.source }) : null);
    }
    function draw() {
      clear(box);
      var caps = S.caps || {};
      var rows = modelRows(caps);
      if (!rows.length) box.appendChild(emptyRow('还没有模型的信息。'));
      else {
        var tbl = h('table', { class: 'table caps-table' }, h('thead', {}, h('tr', {},
          h('th', { text: '模型' }), h('th', { text: '在线' }), h('th', { text: '工具调用' }), h('th', { text: '看图' }),
          h('th', { text: '指位置' }), h('th', { class: 'num', text: '上下文' }))));
        var tb = h('tbody');
        rows.forEach(function (r) {
          tb.appendChild(h('tr', {},
            h('td', {}, h('div', { text: r.name || '模型' }), r.model ? h('div', { class: 'small muted mono', text: r.model }) : null),
            h('td', { class: 'cap-cell cap-' + (r.aliveOk === true ? 'yes' : r.aliveOk === false ? 'down' : 'unknown') },
              h('span', { class: 'cap-val', text: r.alive })),
            cell(r.cells[0]), cell(r.cells[1]), cell(r.cells[2]),
            h('td', { class: 'num' }, h('span', { class: 'cap-val', text: r.context }))));
        });
        tbl.appendChild(tb);
        box.appendChild(h('div', { class: 'table-wrap' }, tbl));
      }
      var hints = rows.filter(function (r) { return r.hint; });
      if (hints.length) {
        box.appendChild(h('p', { class: 'caps-note' }, hints.map(function (r) {
          return (rows.length > 1 ? r.name + '：' : '') + r.hint + '。';
        }).join(' ') + ' 上下文大小自动跟着模型服务走；要自己定，在配置文件里给这个模型写 context_window。'));
      }
      if (caps.embedding) box.appendChild(h('p', { class: 'caps-note' }, '向量模型：' + embeddingLine(caps.embedding) +
        (caps.embedding.kb_engine ? '。向量库：' + kbEngineText(caps.embedding.kb_engine) : '') + '。'));
      var feats = featureLines(caps);
      if (feats.length) {
        box.appendChild(h('div', { class: 'kv-caption caps-feat-cap', text: '各功能' }));
        box.appendChild(featureList(feats, 'feat-list'));
      }
    }
    draw();
    sec.appendChild(box);
    sec.appendChild(h('div', { class: 'form-actions caps-actions' }, btn));
    return sec;
  }

  /** 设置页"外观"：跟随系统加十个主题。每张卡片用那个主题自己的变量画一个小预览，点一下立刻换。 */
  function themeSection() {
    var T = themeApi();
    var sec = section('主题', '换一套配色。点一下立刻生效，不用保存。');
    if (!T) { sec.appendChild(emptyRow('主题没有装好，先用默认的样子。')); return sec; }
    var items = [{ id: 'auto', name: '跟随系统', sub: '浅色用素白，深色用墨夜' }].concat(T.list.map(function (t) {
      return { id: t.id, name: str(t.name), sub: t.dark ? '深色' : '浅色' };
    }));
    var grid = h('div', { class: 'themes', role: 'radiogroup', 'aria-label': '主题' });
    var cards = [];

    function preview(id) {
      return h('span', { class: 'tp-half', 'data-theme': id },
        h('span', { class: 'tp-side' }, h('i'), h('i'), h('i')),
        h('span', { class: 'tp-main' }, h('span', { class: 'tp-bubble' }), h('span', { class: 'tp-line' }),
          h('span', { class: 'tp-line short' }), h('span', { class: 'tp-btn' })));
    }
    function pick(i, focus) {
      var it = items[i];
      if (!it) return;
      if (T.pref() !== it.id) setTheme(it.id);
      mark();
      if (focus) cards[i].focus();
    }
    function mark() {
      var pref = T.pref();
      cards.forEach(function (c, i) {
        var on = items[i].id === pref;
        c.setAttribute('aria-checked', on ? 'true' : 'false');
        c.tabIndex = on ? 0 : -1;
      });
      slideBox(grid, function () { return grid.querySelector('.theme-card[aria-checked="true"] .tp'); }, 'slide-ring');
    }
    items.forEach(function (it, i) {
      var tp = h('span', { class: 'tp', 'aria-hidden': 'true' },
        it.id === 'auto' ? [preview(T.LIGHT || 'plain'), preview(T.DARK || 'ink-night')] : preview(it.id),
        h('span', { class: 'tp-check' }, icon('check', 12)));
      var card = h('button', { class: 'theme-card', type: 'button', role: 'radio', 'aria-checked': 'false', 'data-id': it.id,
        title: it.name + '（' + it.sub + '）',
        on: {
          click: function () { pick(i, false); },
          keydown: function (e) {
            var n = items.length, j = -1;
            if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % n;
            else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i + n - 1) % n;
            else if (e.key === 'Home') j = 0;
            else if (e.key === 'End') j = n - 1;
            if (j < 0) return;
            e.preventDefault();
            pick(j, true);
          }
        } },
        tp, h('span', { class: 'theme-name' }, h('b', { text: it.name }), h('span', { text: it.sub })));
      cards.push(card);
      grid.appendChild(card);
    });
    mark();
    // 用 /主题 指令或者别的页面换了主题，回到这里时选中项跟着变
    T.onChange(function () { if (grid.isConnected) mark(); });
    sec.appendChild(grid);
    return sec;
  }

  var ASR_ENGINES = [
    { id: 'vllm', label: '内网识别服务', desc: '用公司服务器上的语音识别服务，这台电脑不用装任何东西。' },
    { id: 'sherpa', label: '本机识别', desc: '在这台电脑上识别，断网也能用，需要先装好识别程序和模型。' },
    { id: 'off', label: '关闭', desc: '不用语音输入。点麦克风按钮会提示到这里开启。' }
  ];

  /** 设置页的“语音识别”一节。 */
  function asrSection(asr) {
    var f = {
      engine: ['vllm', 'sherpa', 'off'].indexOf(asr.engine) >= 0 ? asr.engine : 'off',
      base_url: str(asr.base_url), model: str(asr.model), api_key: str(asr.api_key),
      language: ['zh', 'en'].indexOf(asr.language) >= 0 ? asr.language : '', sherpa_model_dir: str(asr.sherpa_model_dir)
    };
    var sec = section('语音识别', '输入框旁边的麦克风按钮用它把说的话转成文字。录音只在内存里处理，识别完就丢掉，不保存。');
    var radios = h('div', { class: 'radios', role: 'radiogroup', 'aria-label': '识别方式' });
    ASR_ENGINES.forEach(function (m) {
      var r = h('input', { type: 'radio', name: 'asr_engine', value: m.id, checked: f.engine === m.id,
        on: { change: function () { f.engine = m.id; drawFields(); } } });
      radios.appendChild(h('label', { class: 'radio' }, r, h('span', { class: 'radio-text' },
        h('span', { class: 'radio-label', text: m.label }), h('span', { class: 'radio-desc', text: m.desc }))));
    });
    sec.appendChild(radios);

    function inp(key, ph, cls, type) {
      return h('input', { type: type || 'text', class: cls || '', value: f[key], placeholder: ph, 'aria-label': ph,
        on: { input: function (ev) { f[key] = ev.target.value; } } });
    }
    var lang = h('select', { 'aria-label': '语言' },
      h('option', { value: '', text: '自动判断（中文、英文都行）' }),
      h('option', { value: 'zh', text: '中文' }),
      h('option', { value: 'en', text: '英文' }));
    lang.value = f.language;
    lang.addEventListener('change', function () { f.language = lang.value; });

    var vllmBox = h('div', { class: 'asr-fields' },
      field('服务地址', inp('base_url', '管理员给的地址，以 /v1 结尾', 'mono'), '管理员提供的地址，一般以 /v1 结尾。'),
      field('模型', inp('model', '管理员给的模型名', 'mono')),
      field('密钥', inp('api_key', '没有可留空', 'mono', 'password')));
    var sherpaBox = h('div', { class: 'asr-fields' },
      field('模型目录', inp('sherpa_model_dir', '例如 D:\\模型\\sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17', 'mono'),
        '目录里要有 model.int8.onnx（或 model.onnx）和 tokens.txt。'));
    var langBox = h('div', { class: 'asr-fields' }, field('语言', lang, '大多数时候选“自动判断”。只说一种语言时固定下来可能更准。'));
    sec.appendChild(vllmBox);
    sec.appendChild(sherpaBox);
    sec.appendChild(langBox);
    function drawFields() {
      show(vllmBox, f.engine === 'vllm');
      show(sherpaBox, f.engine === 'sherpa');
      show(langBox, f.engine !== 'off');
    }
    drawFields();

    function payload() {
      return { engine: f.engine, base_url: f.base_url.trim(), model: f.model.trim(), api_key: f.api_key,
        language: f.language, sherpa_model_dir: f.sherpa_model_dir.trim() };
    }
    var out = h('div', { class: 'test-out' });
    sec.appendChild(h('div', { class: 'form-actions' },
      h('button', { class: 'btn btn-primary', type: 'button', text: '保存', on: { click: function () {
        var p = payload();
        if (p.engine === 'vllm' && !p.base_url) throw new Error('选了内网识别服务，要填写服务地址。');
        if (p.engine === 'sherpa' && !p.sherpa_model_dir) throw new Error('选了本机识别，要填写模型目录。');
        return api('POST', '/api/settings', { asr: p }).then(function () {
          S.info.asr_engine = p.engine;
          toast(p.engine === 'off' ? '语音输入已关闭。' : '语音识别已保存。可以点“测试”看看通不通。', 'info');
        });
      } } }),
      h('button', { class: 'btn lock-ok', type: 'button', text: '测试', on: { click: function (ev) {
        var b = ev.currentTarget;
        b.disabled = true;
        clear(out);
        out.appendChild(h('p', { class: 'muted small', text: '正在用一段 1 秒的静音测试，最多等一分钟…' }));
        return api('POST', '/api/settings/test_asr', { asr: payload() }).then(function (r) {
          b.disabled = false;
          clear(out);
          r = r || {};
          var name = (ASR_ENGINES.filter(function (m) { return m.id === r.engine; })[0] || {}).label || str(r.engine);
          out.appendChild(h('div', { class: 'test-row ' + (r.ok ? 'is-ok' : 'is-bad') },
            h('span', { text: name }),
            h('span', { class: 'test-state', text: r.ok ? '通了' : '不通' }),
            h('span', { class: 'small muted', text: str(r.detail) })));
        }, function (e) { b.disabled = false; clear(out); throw e; });
      } } })));
    sec.appendChild(out);
    return sec;
  }

  var DECISION_TEXT = { allow: '自动放行', ask: '问了用户', deny: '被禁用', approved: '用户批准', denied: '用户拒绝', auto: '自动放行' };

  function loadAudit(box) {
    clear(box);
    box.appendChild(h('p', { class: 'muted small', text: '正在加载…' }));
    return api('GET', apiUrl('/api/audit', { limit: 100 })).then(function (rows) {
      clear(box);
      rows = asList(rows, 'audit');
      if (!rows.length) { box.appendChild(emptyRow('还没有记录。')); return; }
      var tbl = h('table', { class: 'table table-dense' }, h('thead', {}, h('tr', {},
        h('th', { text: '时间' }), h('th', { text: '动作' }), h('th', { text: '影响' }), h('th', { text: '决定' }), h('th', { text: '结果' }))));
      var tb = h('tbody');
      rows.forEach(function (r) {
        tb.appendChild(h('tr', {},
          h('td', { class: 'small nowrap', text: formatTime(r.ts) }),
          h('td', {}, h('div', { text: toolInfo(r.tool, {}).verb }), h('div', { class: 'mono small muted', text: r.tool })),
          h('td', { class: 'small', text: riskLabel(r.risk) }),
          h('td', { class: 'small', text: DECISION_TEXT[r.decision] || r.decision || '' }),
          h('td', { class: 'small' }, h('div', { text: r.outcome || '' }), r.detail ? h('div', { class: 'muted', text: clip(r.detail, 100) }) : null)));
      });
      tbl.appendChild(tb);
      box.appendChild(h('div', { class: 'table-wrap' }, tbl));
    });
  }

  /* ---------------- 命令面板 ---------------- */

  var palette = { items: [], shown: [], sel: 0, returnFocus: null };

  function paletteItems() {
    var items = [{ label: '新对话', hint: '回到输入框', keywords: 'new xin duihua 新建 任务', run: function () { go('#/new'); } },
      { label: '快捷键一览', hint: 'Ctrl + /', keywords: 'keys shortcut kuaijiejian 键盘 按键 快捷', run: function () { setTimeout(openKeys, 0); } },
      { label: '搜以前的对话', hint: '按说过的话查找', keywords: '搜索 查找 历史 search 任务', run: focusSearch }];
    S.sessions.forEach(function (s) {
      items.push({ label: s.title || '未命名对话', hint: statusText(s.status, s.meta) + '，' + relativeTime(s.updated), keywords: '对话 任务',
        group: '对话', run: function () { go('#/task/' + encodeURIComponent(s.id)); } });
    });
    Object.keys(PAGES).forEach(function (k) {
      items.push({ label: '打开' + PAGES[k].title, hint: '页面', keywords: k, run: function () { go('#/' + k); } });
    });
    if (S.defaultWs != null && S.wsId !== S.defaultWs) {
      items.push({ label: '回到全部对话', hint: '不用文件夹', keywords: '默认 文件夹 切换', run: function () { setWorkspace(S.defaultWs); } });
    }
    folderList(S.workspaces, S.defaultWs, S.wsId).forEach(function (w) {
      if (w.current) return;
      items.push({ label: '切换到「' + w.name + '」文件夹', hint: w.path, keywords: '文件夹 工作区 切换', run: function () { setWorkspace(w.id); } });
    });
    items.push({ label: '新建文件夹', hint: '创建并打开项目工作区', keywords: '文件夹 工作区 项目 创建', run: function () { openFolderDialog(true); } });
    items.push({ label: '添加文件夹', hint: '用一个文件夹工作', keywords: '文件夹 工作区 连接', run: function () { return connectFolder(); } });
    var vkey = (isMac() ? '⌘' : 'Ctrl') + ' + Shift + M';
    if (V.state === 'recording') items.unshift({ label: '结束录音并识别', hint: vkey, keywords: '语音 麦克风 voice yuyin', run: function () { return toggleVoice(); } });
    else if (V.state === 'idle' && voiceTarget()) items.push({ label: '语音输入', hint: vkey, keywords: '语音 说话 麦克风 录音 voice yuyin', run: function () { return toggleVoice(); } });
    MODES.forEach(function (m) {
      items.push({ label: '批准方式改为「' + m.label + '」', hint: m.desc, keywords: '批准 模式', run: function () { return setMode(m.id); } });
    });
    return items;
  }

  function openPalette() {
    var p = $('palette'), input = $('palette-input');
    if (!p || !input) return;
    closeMenus();
    palette.returnFocus = document.activeElement;
    palette.items = paletteItems();
    input.value = '';
    palette.sel = 0;
    drawPalette();
    p.hidden = false;
    syncScrim();
    document.body.classList.add('palette-open');
    input.focus();
  }

  function closePalette() {
    var p = $('palette');
    if (!p || p.hidden) return false;
    p.hidden = true;
    document.body.classList.remove('palette-open');
    syncScrim();
    if (palette.returnFocus && palette.returnFocus.focus) { try { palette.returnFocus.focus(); } catch (e) { /* 忽略 */ } }
    return true;
  }

  function drawPalette() {
    var list = $('palette-list'), input = $('palette-input');
    if (!list || !input) return;
    palette.shown = filterCommands(palette.items, input.value).slice(0, 40);
    if (palette.sel >= palette.shown.length) palette.sel = Math.max(0, palette.shown.length - 1);
    clear(list);
    if (!palette.shown.length) { list.appendChild(h('p', { class: 'list-empty', text: '没有找到。' })); return; }
    palette.shown.forEach(function (it, i) {
      var sel = i === palette.sel;
      list.appendChild(h('div', { class: 'pal-item' + (sel ? ' is-sel' : ''), role: 'option', id: 'pal-' + i,
        'aria-selected': sel ? 'true' : 'false',
        on: { mousedown: function (e) { e.preventDefault(); }, click: function () { return runPalette(i); },
              mousemove: function () { if (palette.sel !== i) { palette.sel = i; drawPalette(); } } } },
        h('span', { class: 'pal-label', text: it.label }),
        it.hint ? h('span', { class: 'pal-hint', text: it.hint }) : null));
    });
    input.setAttribute('aria-activedescendant', 'pal-' + palette.sel);
    var cur = $('pal-' + palette.sel);
    if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: 'nearest' });
  }

  function runPalette(i) {
    var it = palette.shown[i];
    if (!it) return;
    palette.returnFocus = null;
    closePalette();
    return it.run();
  }

  /* ---------------- 窄屏抽屉 ---------------- */

  function toggleDrawer(side) {
    var cls = 'show-' + side, other = side === 'left' ? 'show-right' : 'show-left';
    var on = !document.body.classList.contains(cls);
    document.body.classList.remove(other);
    document.body.classList.toggle(cls, on);
    syncScrim();
    applyRight();
    if (on) {
      var pane = $(side === 'left' ? 'sidebar' : 'rightpane');
      var f = pane && pane.querySelector('button, a[href], input, select, textarea');
      if (f) f.focus();
    }
  }

  function closeDrawers() {
    var had = document.body.classList.contains('show-left') || document.body.classList.contains('show-right');
    document.body.classList.remove('show-left', 'show-right');
    syncScrim();
    if (had) applyRight();
    return had;
  }

  /* ---------------- 绑定 ---------------- */

  function on(id, ev, fn) {
    var el = $(id);
    if (el) el.addEventListener(ev, guard(fn));
  }

  /** 侧栏收成一条图标时，按钮上的说明跟着换。 */
  function syncCollapse() {
    var b = $('side-collapse');
    if (!b) return;
    var mini = document.body.classList.contains('side-mini');
    b.setAttribute('aria-label', mini ? '展开侧栏' : '收起侧栏');
    b.title = mini ? '展开侧栏' : '收起侧栏';
    b.setAttribute('aria-expanded', mini ? 'false' : 'true');
  }

  function bindStatic() {
    window.addEventListener('focus', function () { if (S.token && S.info.approval_mode) refreshSettings(); });
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden && S.token && S.info.approval_mode) refreshSettings();
    });
    var mac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || '');
    setText($('palette-kbd'), mac ? '⌘ K' : 'Ctrl K');
    paintIcons(document);
    try { document.body.classList.toggle('side-mini', localStorage.getItem('ca.side') === 'mini'); } catch (e) { /* 忽略 */ }
    syncCollapse();
    on('side-collapse', 'click', toggleSide);
    on('keys-close', 'click', closeKeys);

    on('new-task', 'click', function () { go('#/new'); });
    on('open-palette', 'click', openPalette);
    var navs = document.querySelectorAll('.nav-btn[data-view]');
    for (var i = 0; i < navs.length; i++) {
      (function (b) { b.addEventListener('click', guard(function () { go('#/' + b.getAttribute('data-view')); })); })(navs[i]);
    }
    on('task-list', 'click', function () { closeDrawers(); });
    on('folder-connect', 'click', connectFolder);
    on('folder-create', 'click', function () { openFolderDialog(true); });
    on('onboard-create', 'click', function () { openFolderDialog(true); });
    on('folder-browse', 'click', browseFolderParent);
    on('folder-form', 'input', updateDestination);
    on('search-toggle', 'click', function () { showWorkspaceSearch($('workspace-search').hidden); });
    ['home', 'composer'].forEach(function (which) {
      on(which + '-model', 'click', function () { return showModels(which, ''); });
    });

    on('onboard-form', 'submit', submitOnboard);
    on('folder-form', 'submit', submitFolderForm);
    on('folder-cancel', 'click', function () { closeFolderDialog(); });
    on('folder-dialog', 'keydown', function (e) {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeFolderDialog(); return; }
      trapTab(e, $('folder-dialog'));
    });

    bindComposer('home');
    bindComposer('composer');
    on('file-input', 'change', function (e) {
      var which = e.target.getAttribute('data-for') || 'composer';
      if (e.target.files && e.target.files.length) addFiles(which, e.target.files, 'images');
      e.target.value = '';
    });
    on('file-any', 'change', function (e) {
      var which = e.target.getAttribute('data-for') || 'composer';
      if (e.target.files && e.target.files.length) addFiles(which, Array.prototype.slice.call(e.target.files));
      e.target.value = '';
    });
    on('home-mic', 'click', function () { return toggleVoice('home'); });
    on('composer-mic', 'click', function () { return toggleVoice('composer'); });
    renderVoice();
    on('home-mode', 'click', function (e) { openModeMenu(e.currentTarget); });
    ['home', 'composer'].forEach(function (which) {
      on(which + '-deep', 'click', function () { S.deep[which] = !S.deep[which]; renderDeep(); });
    });
    on('composer-mode', 'click', function (e) { openModeMenu(e.currentTarget); });

    on('btn-more', 'click', function (e) { openTaskMenu(e.currentTarget); });
    on('btn-trace', 'click', function () { openTrace(); });
    on('task-search', 'input', onSearchInput);
    on('task-search', 'keydown', function (e) {
      if (e.key === 'Escape' && !e.target.value) {
        e.preventDefault(); e.stopPropagation(); showWorkspaceSearch(false); return;
      }
      if (e.key === 'Escape' && e.target.value) {
        // 先清空搜索，不让 Esc 再去关抽屉
        e.preventDefault();
        e.stopPropagation();
        resetSearch(true);
        renderTaskList();
      } else if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        var st = S.search;
        if (st.timer) { clearTimeout(st.timer); st.timer = null; runSearch(); return; }
        var first = $('task-list') && $('task-list').querySelector('a.task-item');
        if (first) first.click();
      } else if (e.key === 'ArrowDown') {
        var link = $('task-list') && $('task-list').querySelector('a.task-item');
        if (link) { e.preventDefault(); link.focus(); }
      }
    });
    on('btn-right-toggle', 'click', function () { toggleRight(); });
    bindToastBounds();
    bindWeb();
    on('btn-left-toggle', 'click', function () { toggleDrawer('left'); });
    on('jump-attention', 'click', jumpToAttention);
    on('scrim', 'click', function () { closePalette(); closeFolderDialog(); closeKeys(); closeDrawers(); });
    var wrap = $('timeline-wrap');
    if (wrap) wrap.addEventListener('scroll', function () { updateJump(); }, { passive: true });

    on('palette-input', 'input', function () { palette.sel = 0; drawPalette(); });
    on('palette-input', 'keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); palette.sel = Math.min(palette.sel + 1, palette.shown.length - 1); drawPalette(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); palette.sel = Math.max(palette.sel - 1, 0); drawPalette(); }
      else if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); return runPalette(palette.sel); }
      else if (e.key === 'Tab') { e.preventDefault(); }
    });

    document.addEventListener('keydown', guard(function (e) {
      if (e.target && e.target.closest && e.target.closest('.tpl-form, .run-trace, .pv-wide')) return;
      if (moveSlashCard(e)) return;
      if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault();
        if (!closePalette()) openPalette();
        return;
      }
      if (isVoiceShortcut(e)) {
        e.preventDefault();
        closePalette();
        return toggleVoice();
      }
      // 版本 40：几个全局快捷键（和 ChatGPT 的一样，好记）。Ctrl + / 看全部
      var hot = shortcutOf(e);
      if (hot === 'keys') { e.preventDefault(); if (!closeKeys()) openKeys(); return; }
      if (hot === 'new') { e.preventDefault(); closeKeys(); closePalette(); closeMenus(); go('#/new'); setTimeout(function () { focusComposer('key'); }, 0); return; }
      if (hot === 'side') { e.preventDefault(); return toggleSide(); }
      if (hot === 'focus') { e.preventDefault(); closeKeys(); closePalette(); closeMenus(); focusComposer('key'); return; }
      if (hot === 'approve' && !e.caSent && S.route === 'task' && !overlayOpen() && !hasContent('composer')) {
        var sole = soleApproval(S.view, S.busy);
        if (sole) { e.preventDefault(); return decide(sole, true, false); }
        var stopped = S.view && (S.view.status === 'paused' || S.view.status === 'failed');
        if (stopped && !S.stopping[S.view.sid] && !attention(S.view).approvals.length) { e.preventDefault(); return control('resume'); }
      }
      if (e.key === 'Escape') {
        if (closeKeys()) { e.preventDefault(); return; }
        if (closePalette()) return;
        if (closeSlashCard(true)) { e.preventDefault(); return; }
        if (closeFolderDialog()) { e.preventDefault(); return; }
        if (closeDocCard()) { e.preventDefault(); return; }
        if (!e.isComposing && (V.state === 'recording' || V.state === 'starting' || V.state === 'transcribing')) { e.preventDefault(); cancelVoice(); return; }
        if (closeMenus(true)) { e.preventDefault(); return; }
        if (closeDrawers()) return;
        if (S.preview && S.route === 'task') { closePreview(); return; }
        // 只在任务输入框触发。输入法、网页、弹窗和指令菜单保留自己的 Esc 行为。
        if (e.target === $('composer-input') && !e.defaultPrevented && !e.repeat && !e.isComposing &&
            e.keyCode !== 229 && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey &&
            S.route === 'task' && sendMode(composerStatus('composer'), false) === 'stop') {
          e.preventDefault();
          return stopTask('composer');
        }
      }
    }));
    // 指令菜单、指令卡片：点外面就关上（指令菜单在输入框失去焦点时也会关）
    document.addEventListener('mousedown', function (e) {
      var t = e.target;
      var card = $('slash-card'), menu = $('slash-menu');
      if (card && !card.hidden && !card.contains(t)) closeSlashCard(false);
      if (SL.which && menu && !menu.contains(t) && t !== slashInput(SL.which)) closeSlash();
      var hm = $('hash-menu');
      if (HP.which && hm && !hm.contains(t) && t !== composerFor(HP.which).input) closeHash();
    }, true);
    // 点菜单外面就关上菜单（点打开它的按钮由按钮自己处理：再点一次是关）
    document.addEventListener('click', function (e) {
      var t = e.target;
      var openMenu = MENUS.some(function (id) { var m = $(id); return m && !m.hidden; });
      if (!openMenu) return;
      var inside = MENUS.some(function (id) { var m = $(id); return m && !m.hidden && m.contains(t); });
      if (inside || (pop.btn && pop.btn.contains(t))) return;
      closeMenus(false);
    });
    // 菜单里用上下键移动，Tab 离开时关上
    MENUS.forEach(function (id) {
      on(id, 'keydown', function (e) {
        if (e.key === 'Tab') { closeMenus(false); return; }
        if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp' && e.key !== 'Home' && e.key !== 'End') return;
        e.preventDefault();
        var items = Array.prototype.slice.call($(id).querySelectorAll('.menu-item:not([disabled])'));
        if (!items.length) return;
        var i = items.indexOf(document.activeElement);
        var n;
        if (e.key === 'Home' || (i < 0 && e.key === 'ArrowDown')) n = items[0];
        else if (e.key === 'End' || (i < 0 && e.key === 'ArrowUp')) n = items[items.length - 1];
        else n = items[(i + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length];
        if (n) n.focus();
      });
    });
    bindDrop();
    window.addEventListener('hashchange', guard(function () {
      if ($('trace-dialog') && $('trace-dialog').open) $('trace-dialog').close();
      if ($('preview-dialog').open) $('preview-dialog').close();
      if (V.state === 'recording' || V.state === 'starting') { cancelVoice(true); toast('离开了页面，录音已取消。', 'info'); }
      route();
    }));
    window.addEventListener('pagehide', function () { if (V.state !== 'idle') cancelVoice(true); });
    window.addEventListener('resize', function () {
      updateJump(); applyRight(); closeMenus(false);
      if (SL.which) placeSlash($('slash-menu'), SL.which);
      if (SL.card) placeSlash($('slash-card'), SL.card);
    });
    window.addEventListener('error', function (e) {
      if (Date.now() - S.lastRenderError > 5000) { S.lastRenderError = Date.now(); toast('界面出了点问题：' + ((e && e.message) || '未知错误') + '。刷新页面通常能解决。'); }
    });
  }

  /* ---------------- 把文件拖到窗口上 ----------------
   * dragenter / dragleave 在子元素之间会反复触发，用计数判断是不是真的离开了窗口；只在拖的是文件时提示。
   */

  var drag = { depth: 0 };

  function dropTarget() {
    var d = $('folder-dialog');
    if (d && !d.hidden) return null;
    return voiceTarget();      // 新对话页 → home，对话页 → composer，其他页面不收
  }

  function setDropShown(on) {
    var o = $('drop-overlay');
    if (o) o.hidden = !on;
  }

  function bindDrop() {
    window.addEventListener('dragenter', function (e) {
      if (!isFileDrag(e.dataTransfer)) return;
      e.preventDefault();
      drag.depth++;
      if (dropTarget()) setDropShown(true);
    });
    window.addEventListener('dragover', function (e) {
      if (!isFileDrag(e.dataTransfer)) return;
      e.preventDefault();      // 不拦的话浏览器会直接打开这个文件，离开当前页面
      try { e.dataTransfer.dropEffect = dropTarget() ? 'copy' : 'none'; } catch (x) { /* 忽略 */ }
    });
    window.addEventListener('dragleave', function (e) {
      if (!isFileDrag(e.dataTransfer)) return;
      drag.depth = Math.max(0, drag.depth - 1);
      // 有的浏览器计数会对不上：鼠标已经在窗口外面时直接归零
      var w = window.innerWidth || 0, hh = window.innerHeight || 0;
      var outside = !e.relatedTarget && (e.clientX <= 0 || e.clientY <= 0 || (w && e.clientX >= w) || (hh && e.clientY >= hh));
      if (drag.depth === 0 || outside) { drag.depth = 0; setDropShown(false); }
    });
    window.addEventListener('drop', guard(function (e) {
      if (!isFileDrag(e.dataTransfer)) return;
      e.preventDefault();
      drag.depth = 0;
      setDropShown(false);
      var which = dropTarget();
      var files = e.dataTransfer && e.dataTransfer.files ? Array.prototype.slice.call(e.dataTransfer.files) : [];
      if (!files.length) return;
      if (!which) { toast('回到对话页再把文件拖进来。', 'info'); return; }
      addFiles(which, files, 'drop');
      var c = composerFor(which);
      if (c.input) c.input.focus();
    }));
    window.addEventListener('dragend', function () { drag.depth = 0; setDropShown(false); });
  }

  function pickImages(which) {
    var f = $('file-input');
    if (!f) return;
    f.setAttribute('data-for', which);
    f.click();
  }

  // 每分钟刷新一次列表里的“几分钟前”
  setInterval(function () { if (S.token && S.wsId) markDirty('list'); }, 60000);
  setInterval(tickLive, 1000);       // 还在做的那几处用时，每秒更新一次

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', guard(boot));
  else guard(boot)();
})();
