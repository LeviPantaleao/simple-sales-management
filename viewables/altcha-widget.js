/* altcha-widget.js — Self-hosted open-source Proof-of-Work CAPTCHA widget
 * Implements the ALTCHA SHA-256 HMAC challenge-response protocol without
 * third-party trackers, cookies, or external CDN dependencies.
 */
(function(){
  'use strict';

  var enc = new TextEncoder();

  function toHex(buf){
    var bytes = new Uint8Array(buf);
    var out = '';
    for(var i = 0; i < bytes.length; i++){
      out += bytes[i].toString(16).padStart(2, '0');
    }
    return out;
  }

  async function sha256Hex(str){
    var digest = await crypto.subtle.digest('SHA-256', enc.encode(str));
    return toHex(digest);
  }

  async function solveChallenge(ch){
    var salt = String(ch.salt || '');
    var target = String(ch.challenge || '').toLowerCase();
    var maxN = Math.max(1, Number(ch.maxnumber || 50000));

    for(var n = 0; n <= maxN; n++){
      var h = await sha256Hex(salt + String(n));
      if(h === target){
        return n;
      }
      if((n & 255) === 255){
        await new Promise(function(r){ setTimeout(r, 0); });
      }
    }
    return -1;
  }

  function initWidget(root){
    if(!root || root.__altchaInit) return;
    root.__altchaInit = true;

    var url = root.getAttribute('data-challenge-url') || '/api/captcha/challenge';
    var lblIdle = root.getAttribute('data-label-idle') || "I'm not a robot";
    var lblBusy = root.getAttribute('data-label-busy') || 'Verifying…';
    var lblOk   = root.getAttribute('data-label-ok')   || 'Verified';
    var lblErr  = root.getAttribute('data-label-err')  || 'Verification failed. Try again.';

    var btn = root.querySelector('[data-altcha-trigger]');
    var textEl = root.querySelector('[data-altcha-text]');
    var hiddenInput = root.querySelector('input[name="altcha"]');
    var form = root.closest('form');
    var submitBtn = form ? form.querySelector('button[type="submit"]') : null;

    var state = 'idle'; // idle | busy | verified | error

    function setState(next, msg){
      state = next;
      root.dataset.state = next;
      if(textEl) textEl.textContent = msg;
      if(btn) btn.setAttribute('aria-checked', next === 'verified' ? 'true' : 'false');
      if(submitBtn && !submitBtn.hasAttribute('data-force-disabled')){
        submitBtn.disabled = (next !== 'verified');
      }
    }

    setState('idle', lblIdle);

    async function run(){
      if(state === 'busy' || state === 'verified') return;
      if(hiddenInput) hiddenInput.value = '';
      setState('busy', lblBusy);

      try{
        var resp = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
        if(!resp.ok) throw new Error('HTTP ' + resp.status);
        var ch = await resp.json();
        var num = await solveChallenge(ch);
        if(num < 0) throw new Error('No solution');

        var payload = {
          algorithm: ch.algorithm || 'SHA-256',
          challenge: ch.challenge,
          number: num,
          salt: ch.salt,
          signature: ch.signature
        };
        var b64 = btoa(JSON.stringify(payload));
        if(hiddenInput) hiddenInput.value = b64;
        setState('verified', lblOk);
      }catch(e){
        if(hiddenInput) hiddenInput.value = '';
        setState('error', lblErr);
      }
    }

    if(btn){
      btn.addEventListener('click', run);
      btn.addEventListener('keydown', function(e){
        if(e.key === ' ' || e.key === 'Enter'){
          e.preventDefault();
          run();
        }
      });
    }

    if(form){
      form.addEventListener('submit', function(e){
        if(!hiddenInput || !hiddenInput.value){
          e.preventDefault();
          setState('error', lblErr);
        }
      });
    }
  }

  function boot(){
    document.querySelectorAll('[data-altcha-widget]').forEach(initWidget);
  }

  if(document.readyState === 'loading'){
    document.addEventListener('DOMContentLoaded', boot, { once: true });
  }else{
    boot();
  }
})();
