// Business conversation uses its own authenticated route; no legacy CRM actions.
(() => {
  const input = document.getElementById('businessInput');
  const send = document.getElementById('businessSend');
  const welcome = document.getElementById('businessWelcome');
  const messages = document.getElementById('businessMessages');
  const scroll = document.getElementById('businessScroll');
  const dialog = document.getElementById('businessConnections');
  const status = document.getElementById('businessVoiceStatus');
  const mic = document.getElementById('businessMic');
  const root = document.getElementById('businessApp');
  const menu = document.getElementById('businessMobileMenu');
  const backdrop = document.createElement('button');
  backdrop.type = 'button'; backdrop.className = 'business-nav-backdrop';
  backdrop.setAttribute('aria-label', 'Close chat menu'); root.append(backdrop);
  const closeMenu = () => { root.classList.remove('nav-open'); menu.setAttribute('aria-expanded', 'false'); };
  menu.addEventListener('click', () => { root.classList.toggle('nav-open'); menu.setAttribute('aria-expanded', String(root.classList.contains('nav-open'))); });
  backdrop.addEventListener('click', closeMenu);
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeMenu(); });
  let busy = false, voiceActive = false, epoch = 0, history = [];
  let requestController = null;
  let transcript=[], activeScope=null;
  let conversationId=null, conversationRevision=0, chatSummaries=[], loadingChat=false, restorePromise=null;
  let saveQueue=Promise.resolve(), pendingSaveKey=null;
  let lastDeletedChat=null, mutatingChat=false;
  let purchaseMeter=null;
  const attachments=window.createChatAttachments?.(input.parentElement,()=>resize());
  window.businessChatAttachments=attachments;
  document.getElementById('businessAttachBill').addEventListener('click',async()=>{
    if(!attachments?.enabled)return;
    try{await attachments.pick(activeScope);}catch(error){status.textContent=error.message;}
  });
  let taskAgentEnabled=false, intentRouterEnabled=false;
  async function loadTaskCapabilities() {
    try {
      const r = await window.fetchWithAuth('/api/v1/business/task-capabilities');
      if (r && r.ok) {
        const d = await r.json();
        taskAgentEnabled = d.enabled === true;
        attachments?.setEnabled(d.chat_attachments_enabled === true);
        intentRouterEnabled = d.router_enabled === true;
      }
    } catch (_) {}
  }
  loadTaskCapabilities();

  // AI Engine Switcher (Groq <-> Gemini)
  const engineGroqBtn = document.getElementById('engineGroqBtn');
  const engineGeminiBtn = document.getElementById('engineGeminiBtn');

  function updateEngineUI(engine) {
    if (engine === 'gemini') {
      engineGeminiBtn?.classList.add('active');
      engineGroqBtn?.classList.remove('active');
    } else {
      engineGroqBtn?.classList.add('active');
      engineGeminiBtn?.classList.remove('active');
    }
  }

  async function loadActiveEngine() {
    try {
      const res = await window.fetchWithAuth('/api/v1/business/ai-engine');
      if (res && res.ok) {
        const data = await res.json();
        if (data?.engine) updateEngineUI(data.engine);
      }
    } catch (_) {}
  }

  async function switchEngine(engine) {
    engineGroqBtn.disabled = true;
    engineGeminiBtn.disabled = true;
    try {
      const res = await window.fetchWithAuth('/api/v1/business/ai-engine', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ engine })
      });
      if (res && res.ok) {
        const data = await res.json();
        if (data?.engine) updateEngineUI(data.engine);
      } else {
        if (typeof status !== 'undefined' && status) status.textContent = 'AI engine switch nahi ho saka; current server engine active hai.';
        await loadActiveEngine();
      }
    } catch (e) {
      console.warn('Engine switch error:', e);
      if (typeof status !== 'undefined' && status) status.textContent = 'AI engine switch nahi ho saka; current server engine active hai.';
      await loadActiveEngine();
    } finally {
      engineGroqBtn.disabled = false;
      engineGeminiBtn.disabled = false;
    }
  }

  engineGroqBtn?.addEventListener('click', () => switchEngine('groq'));
  engineGeminiBtn?.addEventListener('click', () => switchEngine('gemini'));
  window.addEventListener('business-auth-ready', () => { loadActiveEngine(); loadTaskCapabilities(); });
  loadActiveEngine();
  const taskPolls=new WeakMap();
  function watchAgentTask(node,data,originalText){
    if(!data.task_id||!['queued','running','waiting_context','verification_pending'].includes(data.status))return;
    const old=taskPolls.get(node);if(old)clearTimeout(old);
    const marker=epoch,scope=activeScope;
    taskPolls.set(node,setTimeout(async()=>{
      if(marker!==epoch||scope!==activeScope||!node.isConnected)return;
      try{
        const response=await window.fetchWithAuth('/api/v1/business/tasks/'+encodeURIComponent(data.task_id));
        if(!response.ok)throw new Error('Task status unavailable; retry status check.');
        const current=await response.json();
        if(marker!==epoch||scope!==activeScope||!node.isConnected)return;
        setMessageText(node, displayTextFor(current, current.response), 'assistant');
        if(node.chatRecord)node.chatRecord.text=current.response;
        node.querySelectorAll('.business-tools').forEach(t=>t.remove());
        renderTools(node,current,originalText);
      }catch(error){if(marker===epoch)status.textContent=error.message;}
    },2500));
  }
  function trackPurchaseReview(data){
    if(!purchaseMeter&&window.BillReviewMeter){
      purchaseMeter=new window.BillReviewMeter({active:()=>!busy&&!loadingChat&&!document.hidden&&(document.hasFocus?.()??true)&&!root.inert&&!document.querySelector?.('dialog[open]'),
        send:async sample=>{const response=await window.fetchWithAuth('/api/v1/business/purchase-drafts/'+sample.context.id+'/review-time',{
          method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(sample.body)});if(!response.ok)throw new Error('Review timing pending');}});
      for(const event of ['pointerdown','keydown','input'])root.addEventListener(event,()=>purchaseMeter.activity());
      setInterval(()=>purchaseMeter.tick(),2500);
      setInterval(()=>purchaseMeter.flush().catch(()=>{}),10000);
      window.addEventListener('pagehide',()=>purchaseMeter.flush().catch(()=>{}));
    }
    purchaseMeter?.select(data?.proposal?{id:data.draft_id,revision:data.proposal.revision,scope:JSON.stringify(activeScope)}:null);
  }
  let serverSaveFailed=false;
  const chatList=document.getElementById('businessChatList');
  let browserStorage, legacyStorage, storageWarning='';
  try{browserStorage=window.localStorage;}catch{browserStorage=null;}
  try{legacyStorage=window.sessionStorage;}catch{legacyStorage=null;}
  const store=window.createBusinessChatStore(browserStorage,legacyStorage);
  const persist=(skipServer=false)=>{
    if(!activeScope)return;
    storageWarning=store.write(transcript)?'':'Chat save nahi hui: browser storage unavailable.';
    if(storageWarning)status.textContent=storageWarning;
    if(!skipServer&&!loadingChat&&transcript.length)queueChatSave();
  };
  async function chatApi(path,options={}) {
    const response=await window.fetchWithAuth('/api/v1/business/conversations'+path,options);
    const data=await response.json();
    if(!response.ok)throw Object.assign(new Error(typeof data.detail==='string'?data.detail:'Chat save/load nahi hui.'),{status:response.status});
    return data;
  }
  function renderChatList() {
    chatList.replaceChildren();
    if(lastDeletedChat?.scope===activeScope){
      const notice=document.createElement('div');notice.className='business-history-notice';notice.setAttribute('role','status');
      const label=document.createElement('span');label.textContent='Chat deleted';
      const undo=document.createElement('button');undo.type='button';undo.className='business-chat-undo';undo.textContent='Undo';undo.disabled=mutatingChat;
      undo.addEventListener('click',restoreDeletedChat);notice.append(label,undo);chatList.append(notice);
    }
    if(!chatSummaries.length){const empty=document.createElement('span');empty.className='business-history-empty';empty.textContent='Saved chats yahan dikhenge.';chatList.append(empty);}
    for(const chat of chatSummaries){
      const title=(chat.title||'New chat').replace(/[↗↖↘↙▦◷✧]/g,' ').replace(/([a-z])([A-Z][a-z])/g,'$1 $2').replace(/\s+/g,' ').trim()||'New chat';
      const row=document.createElement('div');row.className='business-chat-row';row.setAttribute('data-active',String(chat.id===conversationId));
      const button=document.createElement('button');button.type='button';button.className='business-chat-open';button.textContent=title;button.title=title;
      button.setAttribute('aria-current',String(chat.id===conversationId));
      button.addEventListener('click',()=>{if(!busy&&!loadingChat&&!mutatingChat)openChat(chat.id);});
      const remove=document.createElement('button');remove.type='button';remove.className='business-chat-delete';remove.title='Delete chat';remove.disabled=mutatingChat;
      remove.setAttribute('aria-label','Delete chat: '+title);
      remove.innerHTML='<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M9 6V4h6v2M5 6l1 14h12l1-14M10 10v6M14 10v6"/></svg>';
      remove.addEventListener('click',()=>deleteChat(chat));
      row.append(button,remove);chatList.append(row);
    }
  }
  async function deleteChat(chat) {
    if(busy||loadingChat||mutatingChat)return;
    const scope=activeScope;mutatingChat=true;renderChatList();
    try {
      await saveQueue;if(scope!==activeScope)return;
      if(serverSaveFailed)throw new Error('Current chat save nahi hui. Delete se pehle retry karein.');
      const current=chatSummaries.find(item=>item.id===chat.id);if(!current)return;
      const removed=await chatApi('/'+encodeURIComponent(chat.id)+'?revision='+current.revision,{method:'DELETE'});
      if(scope!==activeScope)return;
      chatSummaries=chatSummaries.filter(item=>item.id!==chat.id);
      if(conversationId===chat.id){reset();conversationId=null;conversationRevision=0;store.clear();store.selectConversation('new');}
      lastDeletedChat={id:chat.id,revision:removed.revision,scope};
    }catch(error){if(scope===activeScope)status.textContent=error.message;}
    finally{mutatingChat=false;if(scope===activeScope){renderChatList();resize();}}
  }
  async function restoreDeletedChat() {
    if(busy||loadingChat||mutatingChat||lastDeletedChat?.scope!==activeScope)return;
    const removed=lastDeletedChat,scope=activeScope;mutatingChat=true;renderChatList();
    try {
      await saveQueue;if(scope!==activeScope)return;
      const restored=await chatApi('/'+encodeURIComponent(removed.id)+'/restore',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({revision:removed.revision})});
      if(scope!==activeScope)return;
      chatSummaries=[restored,...chatSummaries.filter(item=>item.id!==restored.id)];lastDeletedChat=null;
      await openChat(restored.id);
    }catch(error){if(scope===activeScope)status.textContent=error.message;}
    finally{mutatingChat=false;if(scope===activeScope)renderChatList();}
  }
  function queueChatSave() {
    const scope=activeScope, id=epoch, key=JSON.stringify([scope, id]);
    if(pendingSaveKey===key)return;
    pendingSaveKey=key;
    saveQueue=saveQueue.then(async()=>{
      if(pendingSaveKey===key)pendingSaveKey=null;
      if(scope!==activeScope||id!==epoch)return;
      const snapshot=JSON.parse(JSON.stringify(transcript));
      if(!conversationId){
        const created=await chatApi('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({organization_id:JSON.parse(scope).organization_id})});
        if(scope!==activeScope||id!==epoch)return;
        conversationId=created.id;conversationRevision=created.revision;store.selectConversation(conversationId);
      }
      const updated=await chatApi('/'+encodeURIComponent(conversationId),{method:'PUT',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({revision:conversationRevision,messages:snapshot})});
      if(scope!==activeScope||id!==epoch)return;
      conversationRevision=updated.revision;
      serverSaveFailed=false;
      chatSummaries=[updated,...chatSummaries.filter(chat=>chat.id!==updated.id)].slice(0,100);renderChatList();
    }).catch(error=>{if(pendingSaveKey===key)pendingSaveKey=null;if(scope===activeScope&&id===epoch){serverSaveFailed=true;storageWarning=error.message+' Browser copy rakhi gayi hai.';status.textContent=storageWarning;}});
  }
  async function openChat(chatId) {
    const scope=activeScope;
    loadingChat=true;
    await saveQueue;
    if(serverSaveFailed){status.textContent='Current chat save nahi hui. Pehle connection restore karke retry karein.';loadingChat=false;return;}
    try {
      const data=await chatApi('/'+encodeURIComponent(chatId));
      if(scope!==activeScope)return;
      reset();conversationId=data.id;conversationRevision=data.revision;store.selectConversation(conversationId);
      transcript=data.messages;renderTranscript();store.write(transcript);renderChatList();closeMenu();
    }catch(error){if(scope===activeScope)status.textContent=error.message;}
    finally{loadingChat=false;resize();}
  }
  const audioUrls = new Set();
  const reset = () => {
    purchaseMeter?.select(null);
    attachments?.clear();window.closeChatBillPreviews?.();
    epoch++; pendingSaveKey=null; requestController?.abort(); voice.cancel(); busy = false; history = [];
    transcript=[];storageWarning='';serverSaveFailed=false;
    messages.querySelectorAll('audio').forEach(audio => audio.pause());
    audioUrls.forEach(url => URL.revokeObjectURL(url)); audioUrls.clear();
    messages.replaceChildren(); welcome.hidden = false; input.value = ''; status.textContent = ''; resize();
  };
  const voice = window.createBusinessVoice({
    onTranscript: text => submit(text, true),
    onStatus: text => { status.textContent = text; },
    onActive: active => {
      voiceActive = active; mic.setAttribute('aria-pressed', String(active));
      mic.setAttribute('aria-label', active ? 'Recording roko' : 'AI se bolkar baat karein'); resize();
    }
  });

  const resize = () => {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 130) + 'px';
    send.disabled = busy || voiceActive || (!input.value.trim()&&!attachments?.hasFiles);
    attachments?.lock(busy);
    mic.disabled = busy;
  };
  const connect = () => { closeMenu(); if (!dialog.open) dialog.showModal(); window.openBusinessTally?.(); };
  document.getElementById('businessConnectionBtn').addEventListener('click', connect);
  document.getElementById('businessConnectionTop').addEventListener('click', connect);
  document.getElementById('businessCloseConnections').addEventListener('click', () => dialog.close());
  document.getElementById('businessBackToChat').addEventListener('click', () => dialog.close());
  document.getElementById('businessSignOut').addEventListener('click', () => {
    closeMenu();
    activeScope=null;store.scope(null);
    chatSummaries=[];conversationId=null;renderChatList();
    reset();
    messages.replaceChildren();
    welcome.hidden = false;
    input.value = '';
    resize();
    document.getElementById('logoutBtn').click();
  });
  const workspace = document.getElementById('workspaceSelect');
  if (workspace) {
    document.getElementById('businessWorkspaceSlot').append(workspace);
    workspace.addEventListener('change', () => {
      reset(); activeScope=null;store.scope(null);
      chatSummaries=[];conversationId=null;renderChatList();
    });
  }
  document.querySelectorAll('[data-business-prompt]').forEach(button => {
    button.addEventListener('click', () => {
      input.value = button.dataset.businessPrompt;
      resize(); input.focus();
    });
  });
  document.getElementById('businessNewChat').addEventListener('click', () => {
    if(busy||loadingChat)return;
    const scope=activeScope;loadingChat=true;
    saveQueue.then(()=>{
      if(scope!==activeScope)return;
      if(serverSaveFailed){status.textContent='Current chat save nahi hui. New chat se pehle connection restore karke retry karein.';return;}
      closeMenu();store.clear();store.selectConversation('new');
      reset();conversationId=null;conversationRevision=0;renderChatList();input.focus();
    }).finally(()=>{loadingChat=false;resize();});
  });
  function appendInlineNodes(parent, line) {
    const tokenRe = /(`[^`\n]+`|\*\*[^*\n]+?\*\*|\*[^*\s][^*\n]*?\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>()]+)/g;
    let lastIndex = 0;
    let match;
    while ((match = tokenRe.exec(line)) !== null) {
      if (match.index > lastIndex) {
        parent.append(document.createTextNode(line.slice(lastIndex, match.index)));
      }
      const token = match[0];
      if (token.startsWith('`') && token.endsWith('`')) {
        const code = document.createElement('code');
        code.className = 'bc-code';
        code.textContent = token.slice(1, -1);
        parent.append(code);
      } else if (token.startsWith('**') && token.endsWith('**')) {
        const strong = document.createElement('strong');
        strong.textContent = token.slice(2, -2);
        parent.append(strong);
      } else if (token.startsWith('*') && token.endsWith('*')) {
        const em = document.createElement('em');
        em.textContent = token.slice(1, -1);
        parent.append(em);
      } else if (token.startsWith('[')) {
        const splitAt = token.indexOf('](');
        const label = token.slice(1, splitAt);
        const href = token.slice(splitAt + 2, -1);
        const a = document.createElement('a');
        a.className = 'bc-link';
        a.href = href;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = label;
        parent.append(a);
      } else {
        let href = token;
        let trail = '';
        while (href.length > 8 && /[.,;:!?)]$/.test(href)) {
          trail = href.slice(-1) + trail;
          href = href.slice(0, -1);
        }
        const a = document.createElement('a');
        a.className = 'bc-link';
        a.href = href;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = href;
        parent.append(a);
        if (trail) parent.append(document.createTextNode(trail));
      }
      lastIndex = tokenRe.lastIndex;
    }
    if (lastIndex < line.length) {
      parent.append(document.createTextNode(line.slice(lastIndex)));
    }
  }
  function renderRichText(container, rawText) {
    container.textContent = '';
    const text = String(rawText ?? '').replace(/\r\n?/g, '\n');
    if (!text.trim()) return;
    const lines = text.split('\n');
    const para = [];
    const flushPara = () => {
      if (!para.length) return;
      const p = document.createElement('p');
      p.className = 'bc-p';
      para.forEach((line, idx) => {
        if (idx > 0) p.append(document.createElement('br'));
        appendInlineNodes(p, line);
      });
      container.append(p);
      para.length = 0;
    };
    const isTableSep = line => /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*(?:\s*:?-{3,}:?\s*\|?)?\s*$/.test(line);
    const parseTableRow = line => line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) { flushPara(); i++; continue; }
      if (trimmed.startsWith('```')) {
        flushPara();
        i++;
        const codeLines = [];
        while (i < lines.length && !lines[i].trim().startsWith('```')) { codeLines.push(lines[i]); i++; }
        if (i < lines.length) i++;
        const pre = document.createElement('pre'); pre.className = 'bc-pre';
        const code = document.createElement('code'); code.textContent = codeLines.join('\n');
        pre.append(code); container.append(pre);
        continue;
      }
      if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        flushPara();
        const hr = document.createElement('hr'); hr.className = 'bc-hr';
        container.append(hr); i++; continue;
      }
      const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        flushPara();
        const h = document.createElement(heading[1].length <= 2 ? 'h3' : 'h4');
        h.className = heading[1].length <= 2 ? 'bc-h3' : 'bc-h4';
        appendInlineNodes(h, heading[2]);
        container.append(h); i++; continue;
      }
      if (trimmed.includes('|') && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        flushPara();
        const headers = parseTableRow(lines[i]); i += 2;
        const wrap = document.createElement('div'); wrap.className = 'bc-table-wrap';
        const table = document.createElement('table'); table.className = 'bc-table';
        const thead = document.createElement('thead'); const headTr = document.createElement('tr');
        headers.forEach(cell => { const th = document.createElement('th'); appendInlineNodes(th, cell); headTr.append(th); });
        thead.append(headTr); table.append(thead);
        const tbody = document.createElement('tbody');
        while (i < lines.length && lines[i].trim().includes('|') && !isTableSep(lines[i])) {
          const cells = parseTableRow(lines[i]); const tr = document.createElement('tr');
          headers.forEach((_, idx) => { const td = document.createElement('td'); appendInlineNodes(td, cells[idx] ?? ''); tr.append(td); });
          tbody.append(tr); i++;
        }
        table.append(tbody); wrap.append(table); container.append(wrap); continue;
      }
      if (trimmed.startsWith('>')) {
        flushPara();
        const quote = document.createElement('blockquote'); quote.className = 'bc-quote';
        const qLines = [];
        while (i < lines.length && lines[i].trim().startsWith('>')) { qLines.push(lines[i].trim().replace(/^>\s?/, '')); i++; }
        renderRichText(quote, qLines.join('\n'));
        container.append(quote); continue;
      }
      if (/^\s{0,4}(?:[-*•])\s+/.test(line)) {
        flushPara();
        const ul = document.createElement('ul'); ul.className = 'bc-list';
        let lastLi = null;
        while (i < lines.length) {
          const itemMatch = lines[i].match(/^\s{0,4}(?:[-*•])\s+(.+)$/);
          if (itemMatch) {
            const li = document.createElement('li'); appendInlineNodes(li, itemMatch[1]);
            ul.append(li); lastLi = li; i++;
          } else if (lastLi && /^\s{2,}\S/.test(lines[i]) && !/^\s{0,4}(?:\d+[.)]|[-*•])\s+/.test(lines[i])) {
            const sub = document.createElement('div'); sub.className = 'bc-li-sub';
            appendInlineNodes(sub, lines[i].trim()); lastLi.append(sub); i++;
          } else break;
        }
        container.append(ul); continue;
      }
      if (/^\s{0,4}\d+[.)]\s+/.test(line)) {
        flushPara();
        const ol = document.createElement('ol'); ol.className = 'bc-list bc-ol';
        let lastLi = null;
        while (i < lines.length) {
          const itemMatch = lines[i].match(/^\s{0,4}\d+[.)]\s+(.+)$/);
          if (itemMatch) {
            const li = document.createElement('li'); appendInlineNodes(li, itemMatch[1]);
            ol.append(li); lastLi = li; i++;
          } else if (lastLi && /^\s{2,}\S/.test(lines[i]) && !/^\s{0,4}(?:\d+[.)]|[-*•])\s+/.test(lines[i])) {
            const sub = document.createElement('div'); sub.className = 'bc-li-sub';
            appendInlineNodes(sub, lines[i].trim()); lastLi.append(sub); i++;
          } else break;
        }
        container.append(ol); continue;
      }
      para.push(line); i++;
    }
    flushPara();
  }
  function fmtInrCompact(raw) {
    const s = String(raw ?? '').trim().replace(/^₹\s*/, '');
    const m = /^(-?)(\d+)(\.\d+)?$/.exec(s);
    if (!m) return s || '0';
    const [, sign, intPart, decPart = ''] = m;
    if (intPart.length <= 3) return `${sign}${intPart}${decPart}`;
    const head = intPart.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ',');
    return `${sign}${head},${intPart.slice(-3)}${decPart}`;
  }
  function displayTextFor(data, text) {
    const results = data?.stock_results;
    if (Array.isArray(results) && results.some(r => r.status === 'all' && r.items?.length)) {
      const totalItems = results.reduce((sum, r) => sum + (r.status === 'all' && r.items ? r.items.length : 0), 0);
      const partial = results.some(r => r.status === 'unavailable' || r.status === 'ambiguous');
      const hasSaved = results.some(r => r.data_source === 'saved');
      if (partial) return `Verified companies mein **${totalItems} stock items** mile — kuch companies verify nahi ho payin; details neeche hain:`;
      if (hasSaved) return `Aapke Tally mein **${totalItems} stock items** hain (last synced data ke saath) — neeche puri list dekh sakte hain:`;
      return `Aapke live Tally mein **${totalItems} stock items** mile — neeche closing stock ke saath puri list hai:`;
    }
    if (data?.response_kind === 'purchase_history' && Array.isArray(data?.history_summary) && data.history_summary.length) {
      if (data.ranking_summary?.headline) return data.ranking_summary.headline;
      const supCount = new Set(data.history_summary.map(r => r.supplier).filter(Boolean)).size;
      const itemCount = data.history_summary.length;
      if (data.supplier) return `**${data.supplier}** se purchase summary (${itemCount} ${itemCount === 1 ? 'item' : 'items'}):`;
      if (data.item_name) return `**${data.item_name}** ke suppliers (${supCount} ${supCount === 1 ? 'supplier' : 'suppliers'}):`;
      return `Yeh rahi aapki purchase history (${supCount} suppliers · ${itemCount} items):`;
    }
    if (data?.tasks && typeof text === 'string') return text.split('\n')[0];
    return text;
  }
  function setMessageText(nodeOrEl, text, role) {
    const el = nodeOrEl?.classList?.contains('business-message-text') ? nodeOrEl : nodeOrEl?.querySelector?.('.business-message-text');
    if (!el) return null;
    const resolvedRole = role || (nodeOrEl?.classList?.contains('user') || el.closest?.('.business-message.user') ? 'user' : 'assistant');
    if (resolvedRole === 'user') { el.textContent = text || ''; return el; }
    renderRichText(el, text || '');
    return el;
  }
  function addMessage(text, role, offerConnection = false, restored = null, data = null, skipServerSave = false) {
    const record=restored||{text,role};
    if(!restored){transcript.push(record);transcript=transcript.slice(-300);persist(skipServerSave);}
    const node = document.createElement('div');
    node.chatRecord=record;
    node.className = 'business-message ' + role;
    const messageText = document.createElement('div');
    const visualText = role === 'user' ? text : displayTextFor(restored?.data || data, text);
    messageText.className = 'business-message-text'; setMessageText(messageText, visualText, role);
    node.append(messageText);
    if (offerConnection) {
      const button = document.createElement('button');
      button.type = 'button'; button.textContent = 'Connection details';
      button.addEventListener('click', connect); node.append(button);
    }
    messages.append(node);
    scroll.scrollTop = scroll.scrollHeight;
    return node;
  }
  async function submitAttachments(text){
    busy=true;welcome.hidden=true;voice.cancel();resize();const marker=epoch,scope=activeScope;
    try{
      await saveQueue;if(serverSaveFailed)throw new Error('Chat save pending. Pehle retry karein.');
      if(!conversationId){const created=await chatApi('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({organization_id:JSON.parse(scope).organization_id})});conversationId=created.id;conversationRevision=created.revision;store.selectConversation(conversationId);}
      const payload=await attachments.stage(text,scope);if(marker!==epoch||scope!==activeScope)return;
      const response=await window.fetchWithAuth('/api/v1/business/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...payload,text,conversation_id:conversationId,conversation_revision:conversationRevision})});
      const result=await response.json();if(!response.ok)throw new Error(typeof result.detail==='string'?result.detail:'Bill send failed. Wahi message retry karein.');
      if(marker!==epoch||scope!==activeScope)return;
      conversationRevision=result.conversation_revision;attachments.clear();input.value='';
      loadingChat=true;const chat=await chatApi('/'+encodeURIComponent(conversationId));
      transcript=chat.messages;conversationRevision=chat.revision;messages.replaceChildren();renderTranscript();store.write(transcript);
      chatSummaries=[chat,...chatSummaries.filter(c=>c.id!==chat.id)];renderChatList();status.textContent='';
    }catch(error){if(marker===epoch){status.textContent=error.message;input.value=text;}}
    finally{if(marker===epoch){loadingChat=false;busy=false;resize();}}
  }
  async function submit(text, spoken = false, command = {}) {
    if(!activeScope)await restoreChat();
    if(!activeScope){status.textContent='Chat session load nahi hui. Page refresh karke dobara try karein.';return;}
    text = text.trim();
    if(attachments?.hasFiles&&!busy&&!loadingChat&&!root.inert){await submitAttachments(text);return;}
    if (!text || busy || loadingChat || root.inert) return;
    if (!intentRouterEnabled && !taskAgentEnabled) await loadTaskCapabilities();
    const lastAssistant=[...transcript].reverse().find(m=>m.role==='assistant');
    const newTopic=/\b(?:stock\s+(?:kitna|check|report|dikha)|reports?(?:\s|$)|customers?(?:\s|$)|supplier\s+list|new purchase|nayi purchase|purchase\s+(?:kar|ki|entry)|kharid\w*|khareed\w*|bank\s|payment\s|sales?\s)|स्टॉक|रिपोर्ट|खरीद/i.test(text);
    const taskTurn=command.task_id?{data:{task_id:command.task_id,task_revision:command.expected_revision}}:lastAssistant?.data?.task_id?lastAssistant:[...transcript].reverse().find(m=>m.role==='assistant'&&m.data?.task_id);
    const agentTask=(!command.intent||command.intent==='create_masters')&&(intentRouterEnabled?!!(command.selection||command.context_refresh||command.task_inline):(!newTopic||command.selection||command.context_refresh||command.task_inline))&&(lastAssistant?.data?.task_id||command.selection||command.context_refresh||command.task_inline)?taskTurn?.data:null;
    const inlineNode=agentTask&&command.task_inline?[...messages.children].reverse().find(n=>n.chatRecord?.data?.task_id===agentTask.task_id):null;
    const pending=command.purchase_reply||(intentRouterEnabled?null:agentTask?null:(!command.intent&&!newTopic?lastAssistant?.data?.purchase_assistant:null));
    voice.cancel(); welcome.hidden = true; busy = true;
    const id = epoch;
    requestController = new AbortController();
    if(!inlineNode)addMessage(text, 'user', false, null, null, true); input.value = ''; resize();
    status.textContent = 'Soch raha hoon…';
    try {
      await saveQueue;
      if(id!==epoch)return;
      if(!conversationId&&intentRouterEnabled){
        const created=await chatApi('',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({organization_id:JSON.parse(activeScope).organization_id})});
        if(id!==epoch)return;
        conversationId=created.id;conversationRevision=created.revision;store.selectConversation(conversationId);
      }
      let response = await window.fetchWithAuth(pending?'/api/v1/business/purchase-drafts/'+pending.draft_id+'/chat':'/api/v1/business/command', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        signal: requestController.signal,
        body: JSON.stringify(pending?(pending.resume?{resume:true}:{revision:pending.revision,expected_revision:pending.revision,field:pending.field,answer:text,message:text,
          request_id:window.crypto.randomUUID(),evidence_version:pending.evidence_version||lastAssistant?.data?.evidence_version,
          accept_suggestions:!!pending.accept_suggestions,prepare_preview:!!pending.prepare_preview}):{ text, conversation_history: history.filter(turn=>turn.content?.trim()).slice(-10), ...command,
          request_id: command.request_id || window.crypto.randomUUID(),
          ...(agentTask?{task_id:agentTask.task_id,expected_revision:agentTask.task_revision}:intentRouterEnabled&&taskTurn?.data?.task_id?{candidate_task_id:taskTurn.data.task_id}:{}),
          ...(intentRouterEnabled&&/^[a-f0-9]{32}$/.test(conversationId||'')?{conversation_id:conversationId,conversation_revision:conversationRevision}:{}),
          fields:{...(command.fields||{}),...(/^[a-f0-9]{32}$/.test(conversationId||'')?{purchase_context:conversationId}:{})} })
      });
      if(pending&&[409,422].includes(response.status)){
        if(id!==epoch)return;
        const problem=await response.json();
        const refreshed=await window.fetchWithAuth('/api/v1/business/purchase-drafts/'+pending.draft_id+'/chat',{
          method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({resume:true})});
        if(refreshed.ok){const current=await refreshed.json();current.response=(typeof problem.detail==='string'?problem.detail:'Draft changed; answer dobara review karein.')+'\n'+current.response;
          response={ok:true,json:async()=>current};
        }else response=refreshed;
      }
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        const issues=Array.isArray(error.detail)?error.detail:[];
        const fieldNames={rate:'Rate per bag',quantity:'Quantity',party_name:'Supplier',unit:'Unit',entry_date:'Entry date'};
        const details=issues.map(issue=>{
          const key=issue.loc?.[issue.loc.length-1];
          if(key==='rate' && issue.type==='decimal_max_places')return 'Rate mein maximum 2 decimal places dalein, jaise 199.04.';
          return (fieldNames[key] || key || 'Details')+': '+issue.msg;
        }).join(' ');
        throw new Error(typeof error.detail === 'string' ? error.detail : details || 'Baat process nahi hui. Details check karke dobara try karein.');
      }
      const data = await response.json();
      if (id !== epoch) return;
      if (data?.provider) updateEngineUI(data.provider);
      const node = inlineNode||addMessage(data.response, 'assistant', false, null, data, true);
      if(inlineNode){
        setMessageText(node, displayTextFor(data, data.response), 'assistant');
        if(node.chatRecord)node.chatRecord.text=data.response;
        node.querySelectorAll('.business-tools').forEach(tool=>tool.remove());
      }
      renderTools(node, data, text);
      scroll.scrollTop = scroll.scrollHeight;
      history.push({role:'user',content:text},{role:'assistant',content:data.response.slice(0,4000)});
      history = history.slice(-10); status.textContent = storageWarning;
      if (spoken) {
        status.textContent = 'Jawab ki awaaz bana raha hoon…';
        try {
          const speech = await window.fetchWithAuth('/api/v1/voice/speak', {
            method:'POST', headers:{'Content-Type':'application/json'},
            signal:requestController.signal, body:JSON.stringify({text:data.response.slice(0,2500)})
          });
          if (!speech.ok) throw new Error('speech');
          const blob = await speech.blob();
          if (id !== epoch) return;
          if (!blob.size) throw new Error('empty speech');
          const url = URL.createObjectURL(blob); audioUrls.add(url);
          const audio = document.createElement('audio'); audio.src = url; audio.controls = true;
          audio.setAttribute('aria-label','Assistant ka jawab sunein'); node.append(audio);
          audio.onended = () => { if (id === epoch) status.textContent = 'Agli baat ke liye mic dabayein.'; };
          try { await audio.play(); status.textContent = 'Jawab suniyega…'; }
          catch { status.textContent = 'Jawab sunne ke liye play dabayein.'; }
        } catch (error) {
          if (id === epoch) status.textContent = 'Awaaz nahi bani. Jawab upar text mein hai.';
        }
      }
    } catch (error) {
      if (id === epoch) {
        const rawErr = error?.message || '';
        const isNetErr = /^Failed to fetch|NetworkError|Load failed/i.test(rawErr);
        const message = isNetErr
          ? 'Server ya network connection temporarily interrupt ho gaya. Dobara try karein.'
          : (rawErr || 'AI se jawab nahi aa paya. Dobara try karein.');
        const node=inlineNode||addMessage(message,'assistant');
        if(inlineNode){setMessageText(node, message, 'assistant');node.querySelectorAll('.business-tools').forEach(tool=>tool.remove());if(node.chatRecord)node.chatRecord.text=message;}
        if(agentTask){
          // Refresh only the task status; never replay a rejected selection.
          try{
            const refreshed=await window.fetchWithAuth('/api/v1/business/tasks/'+encodeURIComponent(agentTask.task_id));
            if(!refreshed.ok)throw new Error('Task status unavailable');
            if(refreshed.ok&&id===epoch){const current=await refreshed.json();current.response=message+'\n'+current.response;
              setMessageText(node, displayTextFor(current, current.response), 'assistant');
              if(node.chatRecord)node.chatRecord.text=current.response;
              renderTools(node,current,text);}
          }catch{/* retain current task identity even if status transport fails */
            renderTools(node,{...agentTask,response:message},text);
          }
        } else {
          const retryWrap = document.createElement('div');
          retryWrap.className = 'business-tools';
          toolButton(retryWrap, 'Retry message', () => submit(text, spoken, command));
          node.append(retryWrap);
        }
        input.value = text; status.textContent = 'Message dobara bhej sakte hain.';
      }
    } finally {
      if (id === epoch) { busy = false; requestController = null; resize(); }
    }
  }
  function toolButton(parent, label, handler) {
    const button = document.createElement('button'); button.type = 'button'; button.textContent = label;
    button.addEventListener('click', () => { if (!busy && !root.inert) handler(); }); parent.append(button); return button;
  }
  window.continuePurchaseChat=draftId=>submit('Purchase continue karein',false,{purchase_reply:{draft_id:draftId,resume:true}});
  const contextRefreshes=new WeakMap();
  function schedulePurchaseContext(node,data,originalText){
    // Task turns must retain their durable identity; legacy chat refresh would
    // replace the card with a response lacking task/revision references.
    if(data.task_id)return;
    const pending=['pending','queued','processing','stale'].includes(data.purchase_context?.native_history_status);
    if(!pending||!data.purchase_assistant||!data.draft_id)return;
    const attempt=contextRefreshes.get(node)||0;
    if(attempt>=4)return;
    contextRefreshes.set(node,attempt+1);
    const taskEpoch=epoch,revision=data.purchase_assistant.revision;
    setTimeout(async()=>{
      // A new message, workspace/login change or another tab edit wins.
      if(taskEpoch!==epoch||!node.isConnected||messages.lastElementChild!==node)return;
      try{
        const response=await window.fetchWithAuth('/api/v1/business/purchase-drafts/'+data.draft_id+'/chat',{
          method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({resume:true})});
        if(!response.ok)return;
        const current=await response.json();
        if(taskEpoch!==epoch||!node.isConnected||messages.lastElementChild!==node||current.purchase_assistant?.revision!==revision)return;
        setMessageText(node, displayTextFor(current, current.response), 'assistant');
        if(node.chatRecord)node.chatRecord.text=current.response;
        node.querySelectorAll('.business-tools').forEach(tool=>tool.remove());
        renderTools(node,current,originalText);
      }catch{/* Manual status remains available; no unbounded retry. */}
    },[2000,4000,8000,12000][attempt]);
  }
  async function runRetryAction(button, label, action) {
    if (busy || loadingChat || root.inert) return;
    const marker = epoch;
    busy = true; button.disabled = true; status.textContent = label;
    requestController = new AbortController();
    try {
      await saveQueue;
      if (marker !== epoch) return;
      await action(marker, requestController.signal);
      if (marker === epoch) status.textContent = storageWarning;
    } catch (err) {
      if (marker === epoch) status.textContent = err?.message || 'Retry failed; dobara try karein.';
    } finally {
      if (marker === epoch) { busy = false; requestController = null; resize(); }
      if (button.isConnected) button.disabled = false;
    }
  }
  function renderTools(node, data, originalText) {
    const taskText=node.querySelector('.business-message-text');
    if(taskText){
      taskText.querySelectorAll('.business-thinking').forEach(indicator=>indicator.remove());
      if(data.task_id&&data.progress_active!==false&&['queued','running'].includes(data.status)){
        taskText.textContent='';
        const indicator=document.createElement('span');indicator.className='business-thinking';
        indicator.setAttribute('role','status');indicator.setAttribute('aria-live','polite');
        const label=document.createElement('span');label.textContent=data.document_task?'Bill ki details check ho rahi hain':'Philixa soch rahi hai';indicator.append(label);
        const dots=document.createElement('span');dots.className='business-thinking-dots';dots.setAttribute('aria-hidden','true');
        for(let i=0;i<3;i++){const dot=document.createElement('span');dots.append(dot);}
        indicator.append(dots);taskText.append(indicator);
      }else if(data.task_id&&data.response){setMessageText(taskText, displayTextFor(data, data.response), 'assistant');}
    }
    watchAgentTask(node,data,originalText);
    trackPurchaseReview(data);
    if(data.route_id&&data.can_retry_routing)data.routing_retry_request_id=data.routing_retry_request_id||window.crypto.randomUUID();
    if(node.chatRecord){node.chatRecord.data=data;node.chatRecord.originalText=originalText;persist();}
    if (data.source_meetings?.length) {
      const sources = document.createElement('p');
      sources.className = 'business-hint';
      sources.textContent = 'Sources: ' + data.source_meetings.map(source => `${source.label} · ${source.date}`).join('; ');
      node.append(sources);
    }
    const tools = document.createElement('div'); tools.className = 'business-tools'; node.append(tools);
    if((!data.response_kind||['document_answer','document_upload'].includes(data.response_kind))&&!data.proposal)window.renderChatBillSources?.(tools,data);
    if(data.document_task&&data.status==='needs_input'&&data.attachment_sources?.some(source=>!source.drafts?.length&&['error','paused_budget'].includes(source.extraction_status))){
      const retryId=window.crypto.randomUUID();
      const billRetryBtn=toolButton(tools,'Retry bill check',()=>runRetryAction(billRetryBtn,'Bill dobara check kar raha hoon…',async(marker,signal)=>{
        if(!node.isConnected)return;
        const response=await window.fetchWithAuth('/api/v1/business/tasks/'+encodeURIComponent(data.task_id)+'/resume',{
          method:'POST',headers:{'Content-Type':'application/json'},signal,body:JSON.stringify({expected_revision:data.task_revision,request_id:retryId,retry_documents:true})});
        const result=await response.json();if(!response.ok)throw new Error(typeof result.detail==='string'?result.detail:'Retry unavailable; reload current task.');
        if(marker!==epoch||!node.isConnected)return;
        node.querySelectorAll('.business-tools').forEach(t=>t.remove());renderTools(node,result,originalText);
      }));
    }
    if(data.route_id&&data.can_retry_routing){
      data.routing_retry_request_id=data.routing_retry_request_id||window.crypto.randomUUID();
      const retryBtn=toolButton(tools,'Retry message',()=>runRetryAction(retryBtn,'Dobara try kar raha hoon…',async(marker,signal)=>{
        if(!node.isConnected)return;
        const response=await window.fetchWithAuth('/api/v1/business/routing/'+encodeURIComponent(data.route_id)+'/retry',{
          method:'POST',headers:{'Content-Type':'application/json'},signal,body:JSON.stringify({request_id:data.routing_retry_request_id})});
        const current=await response.json();
        if(!response.ok)throw new Error(typeof current.detail==='string'?current.detail:'Retry unavailable; reload chat.');
        if(marker!==epoch||!node.isConnected)return;
        if(current?.provider)updateEngineUI(current.provider);
        setMessageText(node, displayTextFor(current, current.response), 'assistant');
        if(node.chatRecord)node.chatRecord.text=current.response;
        node.querySelectorAll('.business-tools').forEach(t=>t.remove());renderTools(node,current,originalText);
      }));
    }
    if(data.route_id&&data.issues?.some(i=>['routing_in_progress','dispatch_uncertain'].includes(i.code))){
      toolButton(tools,'Status dekhein',async()=>{
        const checkEpoch=epoch;
        const response=await window.fetchWithAuth('/api/v1/business/routing/'+encodeURIComponent(data.route_id));
        if(!response.ok||checkEpoch!==epoch||!node.isConnected)return;
        const current=await response.json();
        setMessageText(node, displayTextFor(current, current.response), 'assistant');
        if(node.chatRecord)node.chatRecord.text=current.response;
        node.querySelectorAll('.business-tools').forEach(t=>t.remove());renderTools(node,current,originalText);
      });
    }
    if(data.task_id&&data.wait_reason){
      const note=document.createElement('p');note.className='business-hint';
      const delay=data.retry_at?Math.max(0,Math.ceil((Date.parse(data.retry_at)-Date.now())/1000)):null;
      if(data.status==='waiting_context'&&delay!==null){
        note.textContent=delay<=0?'Saved · retry abhi chal raha hai…':(data.wait_reason==='minute_quota'?(data.provider==='groq'?'Groq rate limit':'Rate limit'):'Saved')+' · next attempt '+delay+' sec mein.';
      }else{note.textContent='Task saved hai.';}
      tools.append(note);
    }
    const providerBlocked=data.issues?.some(issue=>['provider_access_denied','provider_authentication','provider_rate_limit','provider_unavailable','provider_request_failed'].includes(issue.code));
    if(data.task_id&&data.can_resume&&(data.wait_reason||providerBlocked))toolButton(tools,'Resume',()=>submit('Saved task continue karo.',false,{task_id:data.task_id,expected_revision:data.task_revision,task_inline:true}));
    const missingMaster=data.issues?.some(issue=>issue?.kind==='identity'&&(issue.field==='party_name'||String(issue.field||'').endsWith(':item_name')));
    if(data.task_id&&data.status==='needs_input'&&missingMaster&&!data.preview&&!data.purchase_assistant){
      toolButton(tools,'+ Tally mein master banayein',()=>submit('Haan, Tally me missing stock/supplier master bana do.',false,{intent:'create_masters',task_id:data.task_id,expected_revision:data.task_revision,task_inline:true}));
    }
    if(data.task_id&&data.company_choices){
      data.company_choices.forEach(company=>toolButton(tools,company.name,()=>submit(company.name,false,{fields:{company_id:company.id}})));
    }
    messages.querySelectorAll('.purchase-answer-controls').forEach(previous=>{previous.hidden=true;});
    if(data.purchase_assistant)tools.className+=' purchase-answer-controls';
    const messageText = node.querySelector('.business-message-text');
    schedulePurchaseContext(node,data,originalText);
    window.renderBusinessTally?.(tools, data, {submit:data.task_id?(text,spoken=false,command={})=>submit(text,spoken,{...command,task_id:data.task_id,expected_revision:data.task_revision,task_inline:true}):submit, toolButton, connect,
      renderMessageText:messageText ? text=>setMessageText(messageText,text,'assistant') : undefined,
      updateMessage:messageText ? text=>{setMessageText(messageText,text,'assistant');if(node.chatRecord){node.chatRecord.text=text;persist();}return messageText;} : undefined,
      updateState:result=>{if(node.chatRecord){node.chatRecord.data={...node.chatRecord.data,...result};persist();}},
      renderResult:(target,result)=>{
        for(let el=target;el&&el!==node;el=el.parentElement){el.classList?.remove('purchase-answer-controls');el.hidden=false;}
        renderTools(target,result,originalText);
      }});
    if (data.choices) {
      data.choices.forEach(customer => toolButton(tools, customer.name, () => submit(originalText || 'Customer details', false,
        {...data.selection_command, client_id: customer.id})));
      toolButton(tools, '+ Customer add karein', () => showToolForm(tools, 'customer_create'));
    }
    if (data.customer) {
      toolButton(tools, 'Contact update', () => showToolForm(tools, 'customer_update', data.customer));
      toolButton(tools, '+ Follow-up', () => showToolForm(tools, 'task_create', data.customer));
      toolButton(tools, 'Message draft', () => showToolForm(tools, 'reminder_draft', data.customer));
    }
    if (data.tasks) {
      data.tasks.forEach(task => {
        const card = document.createElement('div'); card.className = 'business-task-card';
        const label = document.createElement('p'); label.textContent = `${task.customer}: ${task.description}\n${task.due_date || 'Date nahi hai'}${task.overdue ? ' · Overdue' : ''}`; card.append(label);
        toolButton(card, 'Done', () => submit('Ye kaam completed mark karo', false, {intent:'task_complete', fields:{task_id:task.id}})); tools.append(card);
      });
    }
    if (data.preview) {
      const preview = data.preview;
      const card = document.createElement('div'); card.className = 'business-preview-card';
      const title = document.createElement('strong'); title.textContent = preview.title; card.append(title);
      preview.lines.forEach(line => { const p = document.createElement('p'); p.textContent = line; card.append(p); });
      preview.blockers.forEach(line => { const p = document.createElement('p'); p.className = 'business-blocker'; p.textContent = line; card.append(p); });
      const approve = toolButton(card, preview.send ? 'Confirm & send' : 'Confirm & save', () => approvePreview(preview.token, true, card,data));
      approve.disabled = !preview.can_confirm;
      const cancel=toolButton(card, 'Cancel', () => approvePreview(preview.token, false, card,data));
      cancel.disabled=!preview.can_confirm;(tools.querySelector('.purchase-task-panel')||tools).append(card);
    }
  }
  function showToolForm(parent, intent, customer = null) {
    parent.querySelector('form')?.remove();
    const form = document.createElement('form'); form.className = 'business-tool-form';
    const field = (name, label, type = 'text', required = false, value = '') => {
      const wrap = document.createElement('label'); wrap.textContent = label;
      const control = document.createElement('input'); control.name = name; control.type = type; control.required = required; control.value = value; control.maxLength = 500; wrap.append(control); form.append(wrap); return control;
    };
    if (intent === 'customer_create') field('client_name','Customer ka naam','text',true).maxLength = 120;
    if (intent === 'customer_create' || intent === 'customer_update') {
      field('email','Email','email',false,customer?.email || '');
      field('whatsapp_phone','WhatsApp number (country code ke saath)','tel',false,customer?.whatsapp_phone || '');
    } else {
      field('description',intent === 'task_create' ? 'Kya kaam karna hai?' : 'Kya message bhejna hai?','text',true);
      if (intent === 'task_create') field('due_date','Kis date ko?','date',true);
      else {
        const label = document.createElement('label'); label.textContent = 'Kahan bhejna hai?';
        const select = document.createElement('select'); select.name = 'channel';
        [['email','Email'],['whatsapp','WhatsApp'],['both','Dono']].forEach(([value,text]) => { const option = document.createElement('option'); option.value = value; option.textContent = text; select.append(option); });
        label.append(select); form.append(label);
      }
    }
    const button = document.createElement('button'); button.type = 'submit'; button.textContent = 'Preview dekhein'; form.append(button);
    form.addEventListener('submit', event => {
      event.preventDefault(); if (busy || root.inert || voiceActive) return;
      const fields = Object.fromEntries(new FormData(form));
      if (fields.whatsapp_phone) fields.whatsapp_phone = fields.whatsapp_phone.replace(/[\s()-]/g,'');
      Object.keys(fields).forEach(key => { if (!fields[key]) delete fields[key]; });
      if (customer) fields.client_name = customer.name;
      submit(`${customer?.name || fields.client_name || ''}: ${intent === 'task_create' ? 'follow-up preview' : intent === 'reminder_draft' ? 'message preview' : 'customer preview'}`, false,
        {intent,fields,...(customer ? {client_id:customer.id} : {})});
    });
    parent.append(form); form.querySelector('input')?.focus(); scroll.scrollTop = scroll.scrollHeight;
  }
  async function approvePreview(token, approve, card, taskData={}) {
    if (busy || root.inert || voiceActive) return;
    busy = true; const id = epoch; resize();
    const buttons = card.querySelectorAll('button'); buttons.forEach(button => { button.disabled = true; });
    transcript.forEach(record=>{if(record.data?.preview?.token===token)record.data.preview.can_confirm=false;});persist();
    requestController = new AbortController(); status.textContent = approve ? 'Process kar raha hoon…' : 'Cancel kar raha hoon…';
    try {
      const response = await window.fetchWithAuth(taskData.task_id?'/api/v1/business/tasks/'+encodeURIComponent(taskData.task_id)+'/approve':'/api/v1/business/confirm', {method:'POST',headers:{'Content-Type':'application/json'},
        signal:requestController.signal,body:JSON.stringify({token,approve,...(taskData.task_id?{expected_revision:taskData.task_revision}:{})})});
      const data = await response.json().catch(() => ({})); if (id !== epoch) return;
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Action complete nahi hua. Status check karein.');
      const resultNode = taskData.task_id?[...messages.children].find(n=>[...n.querySelectorAll('.business-preview-card')].includes(card)):null;
      const target=resultNode||addMessage(data.response,'assistant');
      if(resultNode){setMessageText(target, data.response, 'assistant');if(target.chatRecord)target.chatRecord.text=data.response;target.querySelectorAll('.business-tools').forEach(tool=>tool.remove());}
      renderTools(target, data, 'Status check'); history.push({role:'assistant',content:data.response.slice(0,4000)}); history = history.slice(-10);
      status.textContent = '';
    } catch (error) {
      if (id === epoch) { const errorNode=addMessage(error.message || 'Status nahi mila. Dobara send na karein; pehle records check karein.','assistant'); renderTools(errorNode, {tally_action:token,response:errorNode.chatRecord.text}, 'Status check'); status.textContent = ''; }
    } finally { if (id === epoch) {busy = false; requestController = null; resize();} }
  }
  document.querySelectorAll('[data-business-command]').forEach(button => {
    button.addEventListener('click', () => { closeMenu(); submit(button.textContent.trim(), false, {intent:button.dataset.businessCommand,fields:button.dataset.businessCommand === 'task_list' ? {when:button.dataset.businessFilter || 'today'} : {}}); });
  });
  document.getElementById('businessComposer').addEventListener('submit', event => {
    event.preventDefault(); if (!voiceActive) submit(input.value);
  });
  input.addEventListener('input', resize);
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault(); document.getElementById('businessComposer').requestSubmit();
    }
  });
  mic.addEventListener('click', () => {
    if (busy) return;
    messages.querySelectorAll('audio').forEach(audio => audio.pause());
    voice.toggle();
  });
  window.addEventListener('pagehide', () => {persist();requestController?.abort();voice.cancel();});
  async function restoreChat() {
    const scope=window.getBusinessChatScope?.();
    if(!scope||!scope.user_id||!scope.organization_id||!scope.session_id)return;
    const signature=JSON.stringify(scope);if(signature===activeScope){await restorePromise;return;}
    restorePromise=(async()=>{
      loadActiveEngine();
      reset();activeScope=signature;store.scope(scope);conversationId=null;conversationRevision=0;loadingChat=true;
      const cached=store.read(), selected=store.conversation();
      transcript=cached;
      try {
        const list=await chatApi('');if(signature!==activeScope)return;
        chatSummaries=list.conversations;
        const selectedChat=selected==='new'?null:chatSummaries.find(chat=>chat.id===selected)||(selected?{id:selected}:chatSummaries[0]);
        if(selectedChat){
          const saved=await chatApi('/'+encodeURIComponent(selectedChat.id));if(signature!==activeScope)return;
          conversationId=saved.id;conversationRevision=saved.revision;transcript=saved.messages;store.selectConversation(conversationId);
        }
      }catch(error){if(signature===activeScope){
        if(error.status===404){transcript=[];store.clear();store.selectConversation('new');}
        else storageWarning=error.message+' Browser copy dikhayi gayi hai.';
      }}
      if(signature!==activeScope)return;
      renderTranscript();renderChatList();loadingChat=false;
      if(!conversationId&&transcript.length)persist();
      status.textContent=storageWarning;
    })();
    try{await restorePromise;}finally{if(signature===activeScope){restorePromise=null;loadingChat=false;resize();}}
  }
  function renderTranscript() {
    const id=epoch;
    for(const record of transcript){
      const node=addMessage(record.text,record.role,false,record);
      if(record.data)try{renderTools(node,record.data,record.originalText);}catch{node.querySelectorAll('.business-tools').forEach(tool=>tool.remove());}
      if(record.role==='assistant'&&record.data?.tally_action&&(!record.data.preview||!record.data.preview.can_confirm)){
        // Status-only reconciliation never resends the approved voucher.
        window.fetchWithAuth('/api/v1/integrations/tally/actions/'+encodeURIComponent(record.data.tally_action)+'/reconcile',{
          method:'POST',headers:{'Content-Type':'application/json'},body:'{}'
        }).then(async response=>{if(!response.ok)return;const result=await response.json();if(id!==epoch)return;
          record.text=result.response||record.text;record.data={...record.data,...result};
          if(result.sync_status&&result.sync_status!=='draft'&&!result.preview)delete record.data.preview;
          setMessageText(node, record.text, record.role);
          node.querySelectorAll('.business-tools').forEach(tool=>tool.remove());renderTools(node,record.data,record.originalText);
        }).catch(()=>{});
      }
    }
    history=transcript.filter(record=>record.text?.trim()).map(record=>({role:record.role,content:record.text.slice(0,4000)})).slice(-10);
    welcome.hidden=transcript.length>0;scroll.scrollTop=scroll.scrollHeight;
  }
  window.addEventListener('business-auth-ready',restoreChat);
  // Keep legacy authentication behavior, while replacing its CRM-specific copy.
  const authTitle = document.getElementById('authTitle');
  const authSubtitle = document.getElementById('authSubtitle');
  const updateAuthCopy = () => {
    if (authTitle.textContent === 'Sign in to Philixa') authSubtitle.textContent = 'Stock, hisab aur daily kaam — ek conversation mein.';
    if (authTitle.textContent === 'Create your Workspace') authSubtitle.textContent = 'Apne business ke liye workspace banayein.';
  };
  new MutationObserver(updateAuthCopy).observe(authTitle, {childList:true});
  const authModal = document.getElementById('authModal');
  const syncAuth = () => {
    root.inert = !authModal.classList.contains('hidden');
    if (root.inert) {
      closeMenu(); reset();
      activeScope=null;store.scope(null);
      chatSummaries=[];conversationId=null;renderChatList();
      welcome.hidden = false; input.value = ''; resize();
    }else restoreChat();
  };
  new MutationObserver(syncAuth).observe(authModal, {attributes:true,attributeFilter:['class']});
  syncAuth();
  updateAuthCopy(); resize();
})();
