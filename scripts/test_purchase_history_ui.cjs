// Verify Purchase History UI Card & concise summary formatting across business-chat.js and business-tally.js.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const crypto = require('node:crypto');

class Node {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.style = {};
    this.dataset = {};
    this.value = '';
    this.scrollHeight = 100;
    this._text = '';
    this.className = '';
    this.hidden = false;
    this.open = false;
    this.attrs = {};
    this.classes = new Set();
    this.classList = {
      contains: x => this.classes.has(x) || this.className.split(/\s+/).includes(x),
      add: x => this.classes.add(x),
      remove: x => this.classes.delete(x),
      toggle: x => {
        if (this.classes.has(x)) this.classes.delete(x);
        else this.classes.add(x);
      },
    };
  }
  get isConnected() { return !!this.parent; }
  get lastElementChild() { return this.children.at(-1) || null; }
  get lastChild() { return this.children.at(-1) || (this._fallbackLast || (this._fallbackLast = { textContent: '' })); }
  get textContent() {
    return this.children.length ? this.children.map(c => c.textContent || '').join('') : this._text;
  }
  set textContent(v) {
    this.children = [];
    this._text = v == null ? '' : String(v);
  }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === 'string') {
        const tn = new Node('#text');
        tn._text = n;
        tn.parent = this;
        this.children.push(tn);
      } else {
        n.parent = this;
        this.children.push(n);
      }
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(n => n !== this);
  }
  setAttribute(k, v) { this.attrs[k] = String(v); this[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(k, fn) { this.listeners[k] = fn; }
  dispatchInput(val) {
    this.value = val;
    if (this.listeners.input) this.listeners.input({ target: this });
  }
  click() { return this.listeners.click?.(); }
  focus() {}
  pause() {}
  querySelector(sel) {
    const found = this.querySelectorAll(sel)[0] || null;
    if (!found && String(sel).includes('submit')) return this.submitButton || (this.submitButton = new Node('button'));
    return found;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = n => {
      for (const c of n.children || []) {
        const match = sel.startsWith('.')
          ? c.className.split(/\s+/).includes(sel.slice(1))
          : c.tag === sel;
        if (match) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}

const samplePayload = {
  status: 'completed',
  response_kind: 'purchase_history',
  company: 'Philixa Test',
  data_source: 'live',
  history_complete: false,
  total_amount: '337550',
  supplier_totals: {
    'Sharma Traders': '8750',
    'TimeNet': '326100',
    'Philixa GST TEST Supplier Local': '2500',
    'Philixa GST TEST Supplier Interstate': '200',
  },
  partial_suppliers: {
    'Philixa GST TEST Supplier Local': ['Discounted historical line needs review.'],
    'Philixa GST TEST Supplier Interstate': ['Discounted historical line needs review.'],
  },
  failed_suppliers: [],
  period: { from_date: '2026-06-03', to_date: '2026-11-30', default: true },
  history_count: 11,
  history_summary: [
    { supplier: 'Philixa GST TEST Supplier Interstate', item: 'Philixa GST TEST Goods5', voucher_type: 'Purchase', quantity: '2', unit: 'bags', amount: '200', rates: ['100'], vouchers: 2 },
    { supplier: 'Philixa GST TEST Supplier Local', item: 'Philixa GST TEST Goods18', voucher_type: 'Purchase', quantity: '11', unit: 'bags', amount: '1100', rates: ['100'], vouchers: 5 },
    { supplier: 'Philixa GST TEST Supplier Local', item: 'Philixa GST TEST Goods5', voucher_type: 'Purchase', quantity: '15', unit: 'bags', amount: '1400', rates: ['100', '87.5'], vouchers: 8 },
    { supplier: 'Sharma Traders', item: 'Cement', voucher_type: 'Purchase', quantity: '25', unit: 'bags', amount: '8750', rates: ['350'], vouchers: 5 },
    { supplier: 'Sharma Traders', item: '=CMD("Cement")<script>alert(1)</script>', voucher_type: 'Receipt Note', quantity: '5', unit: 'bags', amount: '1750', rates: ['350'], vouchers: 1 },
    { supplier: 'TimeNet', item: '18.5" LED Backlit Monitor', voucher_type: 'Purchase', quantity: '12', unit: 'Nos', amount: '91200', rates: ['7600'], vouchers: 1 },
    { supplier: 'TimeNet', item: 'Processor Intel Core i3-10100', voucher_type: 'Purchase', quantity: '12', unit: 'Nos', amount: '119400', rates: ['9950'], vouchers: 1 },
  ],
  history_records: [
    { entry_date: '2026-11-02', supplier: 'TimeNet', item: 'Processor Intel Core i3-10100', quantity: '12', unit: 'Nos', rate: '9950', amount: '119400', invoice_number: 'TNM/21-22/178' },
    { entry_date: '2026-10-02', supplier: 'Sharma Traders', item: 'Cement', quantity: '2', unit: 'bags', rate: '350', amount: '700', invoice_number: '' },
  ],
  response: 'RAW FALLBACK BULLETS FOR VOICE/API\nShould not dominate chat card UI.',
};

const nodes = new Map();
const makeFormControl = () => {
  const c = new Node('input');
  c.checked = false;
  return c;
};
const get = id => {
  if (!nodes.has(id)) {
    const n = new Node('div');
    if (id === 'tallyConnectionForm' || id === 'tallyPairForm') {
      n.elements = {
        company: makeFormControl(), godown: makeFormControl(), purchase_ledger: makeFormControl(),
        sales_ledger: makeFormControl(), test_company: makeFormControl(),
        code: makeFormControl(), replace: makeFormControl(),
      };
      n.elements.namedItem = k => n.elements[k];
    }
    nodes.set(id, n);
  }
  return nodes.get(id);
};
get('authModal').classes.add('hidden');
const savedStorage = new Map();
const storage = { getItem: k => savedStorage.get(k) || null, setItem: (k, v) => savedStorage.set(k, v), removeItem: k => savedStorage.delete(k) };

const capturedBlobs = [];
class FakeBlob {
  constructor(parts, opts) { this.text = parts.join(''); this.type = opts?.type; }
}
const createdUrls = [];
const FakeURL = {
  createObjectURL(blob) { createdUrls.push(blob.text); return 'blob:fake-csv'; },
  revokeObjectURL() {},
};

const document = {
  body: new Node('body'),
  hidden: false,
  getElementById: get,
  querySelectorAll: () => [],
  addEventListener() {},
  createElement: tag => new Node(tag),
  createTextNode: txt => {
    const n = new Node('#text');
    n._text = txt == null ? '' : String(txt);
    return n;
  },
};

const conversations = new Map();
const window = {
  crypto: crypto.webcrypto,
  localStorage: storage,
  sessionStorage: storage,
  getBusinessChatScope: () => ({ user_id: 'u1', organization_id: 'o1', session_id: 's1' }),
  addEventListener() {},
  createBusinessVoice: () => ({ cancel() {}, toggle() {} }),
  fetchWithAuth: async (url, opts = {}) => {
    if (url.endsWith('/task-capabilities')) return { ok: true, json: async () => ({ enabled: true, router_enabled: true }) };
    if (url === '/api/v1/business/conversations' && opts.method === 'POST') {
      const chat = { id: 'a'.repeat(32), revision: 0, messages: [] };
      conversations.set(chat.id, chat);
      return { ok: true, json: async () => chat };
    }
    if (url === '/api/v1/business/conversations') return { ok: true, json: async () => ({ conversations: [...conversations.values()] }) };
    if (url.includes('/conversations/')) return { ok: true, json: async () => ({ id: 'a'.repeat(32), revision: 1, messages: [] }) };
    if (url.endsWith('/helper/status')) return { ok: true, json: async () => ({ paired: true, online: true, connection_state: 'live_available', companies: [] }) };
    if (url.endsWith('/purchase-setup')) return { ok: true, json: async () => ({ configured: true }) };
    if (url.endsWith('/command')) return { ok: true, json: async () => structuredClone(samplePayload) };
    return { ok: true, json: async () => ({}) };
  },
};

const ctx = {
  window,
  document,
  MutationObserver: class { observe() {} },
  setInterval: () => 0,
  clearInterval: () => 0,
  setTimeout: () => 0,
  clearTimeout: () => 0,
  URL: FakeURL,
  Blob: FakeBlob,
  AbortController,
  Date,
  FormData: class {},
  console,
};

vm.runInNewContext(fs.readFileSync('app/web/business-chat-store.js', 'utf8'), ctx);
vm.runInNewContext(fs.readFileSync('app/web/business-tally.js', 'utf8'), ctx);
vm.runInNewContext(fs.readFileSync('app/web/business-chat.js', 'utf8'), ctx);

async function flush() {
  for (let i = 0; i < 150; i++) await Promise.resolve();
}

(async () => {
  await flush();
  const form = get('businessComposer');
  const input = get('businessInput');
  input.value = 'Kaunsa stock humne kis se kharida tha?';
  await form.listeners.submit({ preventDefault() {} });
  await flush();

  const msgs = get('businessMessages');
  assert.equal(msgs.children.length, 2, 'user and assistant messages expected; status=' + get('businessVoiceStatus').textContent);
  const assistantMsg = msgs.children.at(-1);
  assert(assistantMsg, 'assistant message must be appended');

  // 1. Concise 1-line summary intro avoids repeating card header company/total
  const bubbleText = assistantMsg.querySelector('.business-message-text').textContent;
  assert.match(bubbleText, /4 suppliers · 7 items/);
  assert(!bubbleText.includes('3,37,550'), 'grand total lives in card pill, not repeated in intro');
  assert(!bubbleText.includes('RAW FALLBACK BULLETS'), 'concise intro must replace wall of bullets');

  // 2. Single unified table, highest-spend-first order, & Indian formatting
  const card = assistantMsg.querySelector('.business-history-card');
  assert(card, '.business-history-card must render');
  const tables = card.querySelectorAll('.business-history-table');
  assert.equal(tables.length, 1, 'must render one unified table for consistent column alignment');
  assert.equal(tables[0].querySelectorAll('thead').length, 1, 'table header must render only once');
  const groups = card.querySelectorAll('.business-history-group-row');
  assert.equal(groups.length, 4);
  assert.deepEqual(
    groups.map(g => g.querySelector('.business-history-sup-name').textContent),
    ['TimeNet', 'Sharma Traders', 'Philixa GST TEST Supplier Local', 'Philixa GST TEST Supplier Interstate'],
    'suppliers must sort highest spend first',
  );
  const itemTitles = tables[0].querySelectorAll('.business-history-item-title').map(el => el.textContent);
  assert(
    itemTitles.indexOf('Processor Intel Core i3-10100') < itemTitles.indexOf('18.5" LED Backlit Monitor'),
    'items inside a supplier must sort highest spend first',
  );
  const cardText = card.textContent;
  assert(cardText.includes('03 Jun – 30 Nov 2026 · Default 180d'), 'human period range must render');
  assert(cardText.includes('Live · Partial'), 'partial status pill must render');
  assert(cardText.includes('₹3,37,550*'), 'partial grand total pill must mark excluded bills with *');
  assert(cardText.includes('₹1,19,400'), '6-digit Indian comma format expected');
  assert(cardText.includes('₹8,750'), '4-digit Indian comma format expected');
  assert(cardText.includes('₹100 / ₹87.50'), 'decimal rate must pad to 2 decimal places');
  assert(cardText.includes('Receipt Note · 1 bill'), 'Receipt Note kept distinct');

  // 3. Compact warning banner explains partial total clearly
  const warn = card.querySelector('.business-history-warn');
  assert(warn, 'partial warning strip must render');
  assert.match(warn.textContent, /2 supplier\(s\)/);
  assert.match(warn.textContent, /Totals mein excluded bills shamil nahi hain/);

  // 4. Recent voucher lines collapsed by default inside <details>
  const drawer = card.querySelector('.business-history-bills');
  assert(drawer && drawer.tag === 'details', 'bills drawer must be a details element');
  assert.equal(drawer.open, false, 'bills drawer must be collapsed by default');
  assert.match(drawer.querySelector('summary').textContent, /Recent bills \/ voucher lines dekhein \(11\)/);
  assert(drawer.textContent.includes('02 Nov 2026'), 'formatted date expected in bill drawer');
  assert(drawer.textContent.includes('missing'), 'missing ref badge expected when invoice_number blank');

  // 5. Security: zero script tag parsed from item name (textContent used)
  assert.equal(card.querySelectorAll('script').length, 0, 'XSS script element must never be created');
  assert(cardText.includes('<script>alert(1)</script>'), 'raw text preserved safely as text');

  // 6. Search bar filters unified table group rows dynamically
  const search = card.querySelector('.business-stock-search');
  assert(search, 'search input expected for >= 6 rows');
  search.dispatchInput('sharma');
  assert.equal(groups.filter(g => !g.hidden).length, 1);
  search.dispatchInput('nonexistent-item-xyz');
  assert.equal(groups.filter(g => !g.hidden).length, 0);
  search.dispatchInput('');
  assert.equal(groups.filter(g => !g.hidden).length, 4);

  // 7. CSV export escapes formula injection cleanly
  const csvBtn = card.querySelector('.business-history-csv-btn');
  assert(csvBtn, 'CSV button expected');
  csvBtn.click();
  assert.equal(createdUrls.length, 1);
  assert(createdUrls[0].includes('"\'=CMD(""Cement"")<script>alert(1)</script>"'), 'CSV cell must escape leading =');

  // 8. CSS table min-width:0 overrides global min-width:620px so card never clips on right edge
  const chatCss = fs.readFileSync(require('path').join(__dirname, '..', 'app', 'web', 'business-chat.css'), 'utf8');
  assert.match(chatCss, /\.business-stock-table\s*\{[^}]*min-width:\s*0\s*;/);
  assert.match(chatCss, /\.business-history-table\s*\{[^}]*min-width:\s*0\s*;/);

  // 9. Ranking headline renders prominently above purchase table when ranking_summary is present
  samplePayload.ranking_summary = { headline: 'Sabse zyada purchase spend **Processor** par hua (**₹1,19,400**).' };
  input.value = 'SABSE JADA HAMNE KONSA STOCK KHARIDA';
  await form.listeners.submit({ preventDefault() {} });
  await flush();
  const rankedText = get('businessMessages').children.at(-1).querySelector('.business-message-text').textContent;
  assert.match(rankedText, /Sabse zyada purchase spend Processor par hua/);

  console.log('PASS: Purchase history UI card renders Indian ₹ grouping, human dates, partial badges, collapsed bills, safe search and CSV export');
})();
