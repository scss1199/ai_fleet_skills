// Read-only page probe for a Google OAuth client page: splits the redirect-URI section from the
// JavaScript-origins section by heading. Paste into the built-in browser as (<function>)().
() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const REDIR = ['已授權的重新導向 URI', 'Authorised redirect URIs', 'Authorized redirect URIs'];
  const JSO   = ['已授權的 JavaScript 來源', 'Authorised JavaScript origins', 'Authorized JavaScript origins'];
  const TAIL  = ['Additional information', '用戶端密鑰', '其他資訊', 'Client secrets'];
  const heads = [...document.querySelectorAll('h1,h2,h3,h4,[role="heading"]')];
  const hit = (h, names) => names.some(n => norm(h.textContent) === n || norm(h.textContent).startsWith(n));
  const DENIED = ['您需要額外存取權', '其他存取權', 'You need additional access',
                  'additional access', '需要權限', 'permission'];
  const hR = heads.find(h => hit(h, REDIR));
  const hJ = heads.find(h => hit(h, JSO));
  if (!hR) {
    const seen = heads.map(h => norm(h.textContent)).filter(Boolean).slice(0, 25);
    // 「這個帳號沒有這個專案的權限」與「我的選擇器壞了」是不同的指控，必須分開回報。
    const denied = seen.find(t => DENIED.some(d => t.includes(d)));
    return { error: denied ? 'no-access' : 'redirect-heading-not-found',
             denied_message: denied || null, headings: seen };
  }
  const follows = (el, ref) =>
      !!ref && !!(ref.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
  const hT = heads.find(h => hit(h, TAIL) && follows(h, hR));
  const inSection = el => follows(el, hR) && (!hT || follows(hT, el));
  const inputs = [...document.querySelectorAll('input')];
  const buttons = [...document.querySelectorAll('button')];
  const ADD = /新增 URI|Add URI/;
  return {
    redirect_inputs: inputs.map((el, i) => ({ i, value: norm(el.value) })).filter(o => inSection(inputs[o.i])),
    jso_inputs: inputs.map((el, i) => ({ i, value: norm(el.value) }))
        .filter(o => hJ && follows(inputs[o.i], hJ) && follows(hR, inputs[o.i])),
    add_button: buttons.findIndex(b => ADD.test(norm(b.textContent)) && inSection(b)),
    save_button: buttons.findIndex(b => /^(儲存|Save|SAVE)$/.test(norm(b.textContent))),
  };
}
