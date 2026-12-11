/**
 * 轻量 ANSI 终端渲染器。
 *
 * 不依赖 canvas/WebGL：用普通 div + 自动滚动，兼容所有环境。
 * 支持的转义序列（覆盖串口日志常见场景）：
 *   - SGR 颜色/属性：\x1b[0m \x1b[1m \x1b[31m \x1b[0;32;32m 等
 *   - 光标控制：\r（回到行首）、\n（换行）、\b（退格）
 *   - 清屏/清行：\x1b[2J \x1b[K
 *   - 其他 CSI 序列：忽略，不显示乱码
 */
class AnsiTerm {
  constructor(container, opts = {}) {
    this.el = container;
    this.maxLines = opts.maxLines || 4000;
    this.lines = [];          // 每行是 [{text, cls}]
    this.cur = [];            // 当前行缓冲
    this.col = 0;             // 当前列（用于 \r 覆盖）
    this.pending = '';        // 未完成转义序列缓冲
    this.autoScroll = true;
    this.curCls = '';
    this._renderedLines = 0;   // 已渲染到 DOM 的完整行数
    this._curLineEl = null;    // 当前未完成行的 DOM 节点
    this._dirtyAll = true;     // 需要全量重建
    this.hlRules = [];         // 高亮规则（由 setHighlights 注入）

    // 用 innerHTML 重新构建，避免逐节点操作开销
    this.el.style.whiteSpace = 'pre-wrap';
    this.el.style.wordBreak = 'break-all';
    this.el.style.overflowY = 'auto';

    // 手动滚动检测：用户上滚时暂停自动滚动
    this.el.addEventListener('scroll', () => {
      const nearBottom = this.el.scrollHeight - this.el.scrollTop - this.el.clientHeight < 60;
      this.autoScroll = nearBottom;
    });

    // 隐藏的输入焦点代理，用于捕获键盘
    this.focusProxy = document.createElement('textarea');
    this.focusProxy.style.cssText =
      'position:absolute;left:-9999px;top:0;width:1px;height:1px;opacity:0;';
    this.focusProxy.setAttribute('autocomplete', 'off');
    this.focusProxy.setAttribute('autocorrect', 'off');
    this.focusProxy.setAttribute('autocapitalize', 'off');
    this.focusProxy.setAttribute('spellcheck', 'false');
    document.body.appendChild(this.focusProxy);

    this.onData = null;       // 键盘字节回调

    this.focusProxy.addEventListener('keydown', e => {
      if (!this.onData) return;
      // 组合键：Ctrl-<字母>
      if (e.ctrlKey && !e.altKey && !e.metaKey) {
        const k = e.key.toLowerCase();
        if (k.length === 1 && k >= 'a' && k <= 'z') {
          e.preventDefault();
          this.onData(String.fromCharCode(k.charCodeAt(0) - 96));
          return;
        }
        if (e.key === '[') { e.preventDefault(); this.onData('\x1b'); return; }
        if (e.key === '\\') { e.preventDefault(); this.onData('\x1c'); return; }
        if (e.key === ']') { e.preventDefault(); this.onData('\x1d'); return; }
      }
      // 特殊键 → 标准终端转义序列
      const map = {
        'Enter': '\r',
        'Backspace': '\x7f',
        'Tab': '\t',
        'Escape': '\x1b',
        'ArrowUp': '\x1b[A',
        'ArrowDown': '\x1b[B',
        'ArrowRight': '\x1b[C',
        'ArrowLeft': '\x1b[D',
        'Home': '\x1b[H',
        'End': '\x1b[F',
        'Delete': '\x1b[3~',
        'PageUp': '\x1b[5~',
        'PageDown': '\x1b[6~'
      };
      if (map[e.key]) {
        e.preventDefault();
        this.onData(map[e.key]);
        return;
      }
      // 普通可打印字符
      if (e.key.length === 1 && !e.ctrlKey && !e.metaKey) {
        e.preventDefault();
        this.onData(e.key);
      }
    });

    // 点击终端区域聚焦
    this.el.addEventListener('mousedown', e => {
      // 允许用户选中文字复制
      if (window.getSelection().toString()) return;
      setTimeout(() => this.focus(), 0);
    });
  }

  focus() {
    try { this.focusProxy.focus(); } catch (_) {}
  }

  clear() {
    this.lines = [];
    this.cur = [];
    this.col = 0;
    this.curCls = '';
    this._dirtyAll = true;
    this.render(true);
  }

  /**
   * 设置高亮规则并重新渲染已有内容。
   * 规则结构：[{name, pattern, color, bold}]
   * 匹配到的行整体着色（先命中先生效）。
   */
  setHighlights(rules) {
    this.hlRules = [];
    for (const r of (rules || [])) {
      try {
        this.hlRules.push({
          re: new RegExp(r.pattern, 'i'),
          color: r.color || '#d4d4d4',
          bold: !!r.bold
        });
      } catch (_) { /* 无效正则跳过 */ }
    }
    // 全量重绘
    this._dirtyAll = true;
    this.render(true);
  }

  /** 取纯文本行（导出用），已剥离 ANSI。 */
  getTextLines() {
    const out = [];
    for (const l of this.lines) out.push(l.text);
    if (this.cur.length) out.push(this.cur.map(c => c.text).join(''));
    return out;
  }

  /** 根据高亮规则返回该行应使用的样式。 */
  hlFor(text) {
    if (!this.hlRules) return null;
    for (const r of this.hlRules) {
      if (r.re.test(text)) return r;
    }
    return null;
  }

  /** 写入原始文本（含 ANSI 转义）。 */
  write(text) {
    let i = 0;
    const n = text.length;
    while (i < n) {
      const ch = text[i];

      // 转义序列
      if (ch === '\x1b') {
        const rest = text.slice(i);
        const m = rest.match(/^\x1b\[([0-9;]*)([A-Za-z])/);
        if (m) {
          this.handleCsi(m[1], m[2]);
          i += m[0].length;
          continue;
        }
        const m2 = rest.match(/^\x1b\][^\x07]*\x07/);
        if (m2) { i += m2[0].length; continue; }   // OSC 忽略
        i += 1;
        continue;
      }

      if (ch === '\r') { this.col = 0; i++; continue; }
      if (ch === '\n') { this.newLine(); i++; continue; }
      if (ch === '\b') {
        if (this.col > 0) this.col--;
        i++;
        continue;
      }
      if (ch === '\x07') { i++; continue; }        // bell
      if (ch === '\t') {
        const pad = 8 - (this.col % 8);
        for (let k = 0; k < pad; k++) this.putChar(' ');
        i++;
        continue;
      }
      if (ch < ' ') { i++; continue; }             // 其他控制字符

      this.putChar(ch);
      i++;
    }
    this.render();
  }

  putChar(ch) {
    while (this.cur.length < this.col) this.cur.push({ text: ' ', cls: '' });
    this.cur[this.col] = { text: ch, cls: this.curCls };
    this.col++;
  }

  newLine() {
    // 合并成完整行
    const text = this.cur.map(c => c.text).join('');
    this.lines.push({ chars: this.cur, text: text });
    if (this.lines.length > this.maxLines) {
      this.lines.splice(0, this.lines.length - this.maxLines);
    }
    this.cur = [];
    this.col = 0;
  }

  handleCsi(params, cmd) {
    if (cmd === 'm') {
      this.applySgr(params);
      return;
    }
    if (cmd === 'J') {
      if (params === '2' || params === '') this.clear();
      return;
    }
    if (cmd === 'K') {
      // 清行尾
      this.cur = this.cur.slice(0, this.col);
      return;
    }
    // 其他（光标移动、定位等）忽略
  }

  applySgr(params) {
    if (params === '' || params === '0') {
      this.curCls = '';
      return;
    }
    const codes = params.split(';').map(x => parseInt(x, 10)).filter(x => !isNaN(x));
    const classes = [];
    for (const c of codes) {
      if (c === 0) { this.curCls = ''; return; }
      if (c === 1) classes.push('ansi-bold');
      else if (c === 2) classes.push('ansi-dim');
      else if (c === 4) classes.push('ansi-underline');
      else if (c === 7) classes.push('ansi-reverse');
      else if (c >= 30 && c <= 37) classes.push('ansi-fg-' + c);
      else if (c >= 90 && c <= 97) classes.push('ansi-fg-' + c);
      else if (c === 39) { /* 默认前景 */ }
      else if (c >= 40 && c <= 47) classes.push('ansi-bg-' + c);
      else if (c >= 100 && c <= 107) classes.push('ansi-bg-' + c);
      else if (c === 49) { /* 默认背景 */ }
    }
    if (classes.length) {
      this.curCls = classes.join(' ');
    }
  }

  render(force = false) {
    // 增量渲染：已提交的行只追加一次，当前行原地更新
    const needRebuild = force || this._dirtyAll;

    if (needRebuild) {
      this.el.replaceChildren();
      this._renderedLines = 0;
      this._curLineEl = null;
      this._dirtyAll = false;
    }

    // 1) 追加新提交的行
    while (this._renderedLines < this.lines.length) {
      const l = this.lines[this._renderedLines++];
      this.el.appendChild(this.buildLine(l.chars, l.text));
    }

    // 2) 更新/创建当前未完成的行
    const hasCur = this.cur.length > 0 || this.col > 0;
    if (hasCur) {
      const div = this.buildLine(this.cur, this.cur.map(c => c.text).join(''));
      if (this._curLineEl && this._curLineEl.parentNode === this.el) {
        this.el.replaceChild(div, this._curLineEl);
      } else {
        this.el.appendChild(div);
      }
      this._curLineEl = div;
    } else if (this._curLineEl && this._curLineEl.parentNode === this.el) {
      this.el.removeChild(this._curLineEl);
      this._curLineEl = null;
    }

    // 3) 裁剪 DOM 节点，防止无限增长
    while (this.el.childNodes.length > this.maxLines) {
      this.el.removeChild(this.el.firstChild);
    }

    if (this.autoScroll || force) {
      this.el.scrollTop = this.el.scrollHeight;
    }
  }

  /** 把一行字符数组构建成 div，相同样式的连续字符合并成一个 span。 */
  buildLine(chars, text) {
    const div = document.createElement('div');

    // 高亮规则优先：命中则整行覆盖颜色
    const hl = text ? this.hlFor(text) : null;
    if (hl) {
      div.style.color = hl.color;
      if (hl.bold) div.style.fontWeight = '700';
      div.textContent = text || '\u00a0';
      return div;
    }

    if (!chars || !chars.length) {
      div.textContent = text === '' ? '\u00a0' : text;
      return div;
    }
    let group = [];
    let groupCls = chars[0].cls;
    const flush = () => {
      if (!group.length) return;
      const span = document.createElement('span');
      if (groupCls) span.className = groupCls;
      span.textContent = group.join('');
      div.appendChild(span);
      group = [];
    };
    for (const c of chars) {
      if (c.cls !== groupCls) {
        flush();
        groupCls = c.cls;
      }
      group.push(c.text);
    }
    flush();
    if (!div.childNodes.length) div.textContent = '\u00a0';
    return div;
  }
}
