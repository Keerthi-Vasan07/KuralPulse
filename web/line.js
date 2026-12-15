/* Browser phone line: answers calls placed by campaigns using the real call engine.
   Speech output: Web Speech synthesis. Speech input: Web Speech recognition. Keypad: on-screen or keyboard.
   Open answers are also recorded (MediaRecorder) and uploaded so the audio is kept with the transcript. */
(() => {
  const { api, esc, toast } = KP;
  document.getElementById('logo').innerHTML = KP.BRAND_SVG;
  const $ = (id) => document.getElementById(id);
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const synth = window.speechSynthesis;

  const C = { call: null, who: '', busy: false, listening: false, spokenToken: 0, rec: null, recorder: null, chunks: [],
              stream: null, ctx: null, analyser: null, raf: 0, timer: 0, idleTimer: 0, micOk: false, lastTurn: null };

  // ------------------------------------------------------------------ environment note
  function envNote() {
    const bits = [];
    bits.push(SR ? '<span class="chip completed">Voice recognition available</span>' : '<span class="chip failed">Voice recognition not supported in this browser - use the keypad, or open in Chrome/Edge</span>');
    bits.push(synth ? '<span class="chip completed">Speech output available</span>' : '<span class="chip failed">No speech output - captions only</span>');
    $('env').innerHTML = bits.join(' ');
  }

  // ------------------------------------------------------------------ ringing list
  let pollTimer = 0;
  async function poll() {
    if (C.call) return;
    try {
      const { items } = await api('GET', '/api/line/ringing');
      $('none').classList.toggle('hidden', items.length > 0);
      $('ringing').innerHTML = items.map((c) => `<div class="ring"><span class="pulse"></span>
        <div style="flex:1"><strong>${esc(c.name || c.phone)}</strong> <span class="muted small">${esc(c.phone)}</span>
        <div class="small">${esc(c.campaign)} - ${esc(c.language)} - attempt ${c.attempt_no} - ${c.seconds_left}s left</div></div>
        <button class="primary" data-answer="${c.id}" data-who="${esc(c.name || c.phone)}">Answer</button></div>`).join('');
      document.querySelectorAll('button[data-answer]').forEach((b) => b.addEventListener('click', () => answer(b.dataset.answer, b.dataset.who)));
    } catch (e) { if (e.status !== 401) { /* transient */ } }
  }

  // ------------------------------------------------------------------ keypad
  const keys = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '*', '0', '#'];
  $('pad').innerHTML = keys.map((k) => `<button type="button" data-k="${k}" aria-label="Key ${k === '*' ? 'star' : k === '#' ? 'hash' : k}">${k}</button>`).join('');
  $('pad').addEventListener('click', (e) => { const b = e.target.closest('button[data-k]'); if (b) press(b.dataset.k); });
  document.addEventListener('keydown', (e) => {
    if (!C.call || e.ctrlKey || e.metaKey || e.altKey) return;
    if (/^[0-9*#]$/.test(e.key)) { e.preventDefault(); press(e.key); }
  });
  $('hangup').addEventListener('click', () => hangup(true));

  function flash(k) {
    const b = $('pad').querySelector(`[data-k="${CSS.escape(k)}"]`);
    if (!b) return;
    b.classList.add('active');
    setTimeout(() => b.classList.remove('active'), 180);
  }

  function press(k) {
    if (!C.call || C.busy) return;
    flash(k);
    interruptSpeech();   // barge-in: a key press cuts the prompt short
    submit({ type: 'dtmf', digits: k }, `You pressed ${k}`);
  }

  // ------------------------------------------------------------------ captions
  function caption(text, cls) {
    const p = document.createElement('p');
    if (cls) p.className = cls;
    p.textContent = text;
    p.setAttribute('dir', 'auto');
    $('caption').appendChild(p);
    $('caption').scrollTop = $('caption').scrollHeight;
  }
  function clearCaption() { $('caption').innerHTML = ''; }
  function setStatus(label) { $('st-label').textContent = label; }
  function setHint(t) { $('hint').textContent = t || ''; }

  // ------------------------------------------------------------------ speech output
  let voices = [];
  function loadVoices() { voices = synth ? synth.getVoices() : []; }
  if (synth) { loadVoices(); synth.addEventListener?.('voiceschanged', loadVoices); }

  function pickVoice(bcp47) {
    const want = bcp47.toLowerCase();
    const primary = want.split('-')[0];
    return voices.find((v) => v.lang.replace('_', '-').toLowerCase() === want)
      || voices.find((v) => v.lang.replace('_', '-').toLowerCase().startsWith(primary + '-'))
      || voices.find((v) => v.lang.toLowerCase() === primary) || null;
  }

  function speakOne(item, token) {
    return new Promise((resolve) => {
      if (!synth || token !== C.spokenToken) { resolve(); return; }
      const u = new SpeechSynthesisUtterance(item.text);
      u.lang = item.bcp47;
      const v = pickVoice(item.bcp47);
      if (v) u.voice = v;
      u.rate = 0.92;
      let done = false;
      const finish = () => { if (!done) { done = true; clearTimeout(guard); resolve(); } };
      // No installed voice (or a stuck engine) must not freeze the call: fall back to a reading-time delay.
      const guard = setTimeout(finish, Math.max(2500, item.text.length * 110 + 2500));
      u.onend = finish; u.onerror = finish;
      synth.speak(u);
      if (!v) setHint(`No ${item.bcp47} voice installed in this browser: showing captions only.`);
    });
  }

  async function sayAll(items) {
    const token = ++C.spokenToken;
    for (const it of items) {
      if (token !== C.spokenToken) return false;
      caption(it.text);
      await speakOne(it, token);
    }
    return token === C.spokenToken;
  }

  function interruptSpeech() { C.spokenToken++; try { synth && synth.cancel(); } catch (e) { /* ignore */ } }

  // ------------------------------------------------------------------ microphone meter
  async function openMic() {
    try {
      C.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: false } });
      C.micOk = true;
      const AC = window.AudioContext || window.webkitAudioContext;
      C.ctx = new AC();
      const src = C.ctx.createMediaStreamSource(C.stream);
      C.analyser = C.ctx.createAnalyser();
      C.analyser.fftSize = 256;
      src.connect(C.analyser);
      drawMeter();
    } catch (e) {
      C.micOk = false;
      setHint('Microphone not available: use the keypad. (' + (e.name || 'error') + ')');
    }
  }

  function drawMeter() {
    const cv = $('meter'), g = cv.getContext('2d');
    const data = new Uint8Array(C.analyser.frequencyBinCount);
    const loop = () => {
      C.analyser.getByteFrequencyData(data);
      g.clearRect(0, 0, cv.width, cv.height);
      const bars = 48, w = cv.width / bars;
      for (let i = 0; i < bars; i++) {
        const v = data[Math.floor((i / bars) * data.length * 0.6)] / 255;
        const h = Math.max(2, v * cv.height);
        g.fillStyle = C.listening ? '#3fd0c6' : '#2c5c58';
        g.fillRect(i * w + 1, (cv.height - h) / 2, w - 2, h);
      }
      C.raf = requestAnimationFrame(loop);
    };
    loop();
  }

  function closeMic() {
    cancelAnimationFrame(C.raf);
    if (C.stream) C.stream.getTracks().forEach((t) => t.stop());
    if (C.ctx) C.ctx.close().catch(() => {});
    C.stream = C.ctx = C.analyser = null; C.micOk = false;
  }

  // ------------------------------------------------------------------ listening
  function stopListening() {
    C.listening = false;
    clearTimeout(C.timer); clearTimeout(C.idleTimer);
    if (C.rec) { const r = C.rec; C.rec = null; r.onresult = r.onerror = r.onend = null; try { r.abort(); } catch (e) { /* ignore */ } }
    if (C.recorder && C.recorder.state !== 'inactive') { try { C.recorder.stop(); } catch (e) { /* ignore */ } }
  }

  function startListening(spec) {
    C.listening = true;
    const voiceMode = spec.mode !== 'dtmf';
    const isOpen = spec.mode === 'record';
    setHint(spec.mode === 'dtmf' ? 'Use the keypad to answer.' : isOpen ? `Speak your answer (up to ${spec.max_seconds}s). Press # when done.` : 'Speak, or press a key.');
    let heard = '', conf = null, gotSpeech = false;
    const hardStop = isOpen ? spec.max_seconds * 1000 : null;

    const done = () => {
      if (!C.listening) return;
      const text = heard.trim();
      if (text) submit({ type: 'speech', text, confidence: conf }, `You said: ${text}`);
      else submit({ type: 'silence' }, '(no answer heard)');
    };

    if (voiceMode && SR && C.micOk) {
      const rec = new SR();
      rec.lang = spec.bcp47; rec.interimResults = true; rec.continuous = isOpen; rec.maxAlternatives = 1;
      rec.onresult = (e) => {
        let finalText = '', interim = '', confs = [];
        for (let i = 0; i < e.results.length; i++) {
          const r = e.results[i];
          if (r.isFinal) { finalText += r[0].transcript + ' '; if (r[0].confidence) confs.push(r[0].confidence); } else interim += r[0].transcript;
        }
        heard = finalText || interim;
        if (confs.length) conf = confs.reduce((a, b) => a + b, 0) / confs.length;
        if (!gotSpeech) { gotSpeech = true; clearTimeout(C.timer); C.timer = setTimeout(done, (hardStop || 9000)); }
        setHint('Hearing: ' + heard);
        if (isOpen) { clearTimeout(C.idleTimer); C.idleTimer = setTimeout(done, 2600); }
        else if (finalText) done();
      };
      rec.onerror = (e) => {
        if (e.error === 'not-allowed' || e.error === 'service-not-allowed') { setHint('Voice recognition is blocked: use the keypad.'); C.micOk = false; }
        else if (e.error === 'language-not-supported') setHint(`This browser cannot recognise ${spec.bcp47}: use the keypad.`);
        else if (e.error === 'network') setHint('Voice recognition needs an internet connection: use the keypad.');
      };
      rec.onend = () => { if (C.listening && !isOpen && !heard) { /* ended without speech: let the timeout report silence */ } else if (C.listening && isOpen && heard) done(); };
      C.rec = rec;
      try { rec.start(); } catch (e) { /* already started */ }
    }
    if (isOpen && C.stream && window.MediaRecorder) {
      try {
        C.chunks = [];
        C.recorder = new MediaRecorder(C.stream);
        C.recorder.ondataavailable = (e) => { if (e.data.size) C.chunks.push(e.data); };
        C.recorder.start();
      } catch (e) { C.recorder = null; }
    }
    C.timer = setTimeout(done, (spec.timeout || 6) * 1000 + (isOpen ? 4000 : 0));
  }

  // ------------------------------------------------------------------ turn loop
  // Stop the recorder we own and resolve with the finished recording (or null).
  function finishRecording(rec) {
    if (!rec) return Promise.resolve(null);
    return new Promise((resolve) => {
      const out = () => resolve(C.chunks.length ? new Blob(C.chunks, { type: rec.mimeType || 'audio/webm' }) : null);
      if (rec.state === 'inactive') { out(); return; }
      const guard = setTimeout(out, 1500);
      rec.onstop = () => { clearTimeout(guard); out(); };
      try { rec.stop(); } catch (e) { clearTimeout(guard); out(); }
    });
  }

  async function submit(ev, shown) {
    if (!C.call || C.busy) return;
    C.busy = true;
    const callId = C.call;
    const rec = C.recorder;       // take ownership before stopListening() touches it
    C.recorder = null;
    stopListening();
    setHint('');
    try {
      const blob = await finishRecording(rec);
      if (blob && blob.size > 800 && ev.type === 'speech') {
        try { ev.audio = (await api('POST', `/api/calls/${callId}/audio`, blob, { contentType: blob.type || 'audio/webm' })).ref; }
        catch (e) { /* keep the transcript even if the audio upload fails */ }
      }
      if (shown) { clearCaption(); caption(shown, 'you'); }   // each turn starts from what the respondent just did
      const turn = await api('POST', `/api/calls/${callId}/event`, ev);
      C.busy = false;
      await runTurn(turn);
    } catch (e) {
      C.busy = false;
      if (e.status === 409) { endCall('The call has ended.'); return; }
      toast(e.message, true);
      if (C.call) startListening(C.lastTurn && C.lastTurn.listen ? C.lastTurn.listen : { mode: 'dtmf', timeout: 6 });
    }
  }

  async function runTurn(turn) {
    if (!C.call) return;
    C.lastTurn = turn;
    setStatus(turn.label || '');
    if (turn.say.length && !turn.listen) { /* final goodbye */ }
    clearTimeout(C.timer);
    const completed = await sayAll(turn.say);
    if (!C.call) return;
    if (turn.end) { endCall(`Call ended: ${turn.label}`); return; }
    if (!completed) return; // a key press interrupted the prompt; its own turn takes over
    if (turn.listen) startListening(turn.listen);
  }

  async function answer(callId, who) {
    if (C.call) return;
    C.call = callId; C.who = who;
    $('idle').classList.add('hidden'); $('incall').classList.remove('hidden');
    clearCaption(); setStatus('Connecting'); $('st-who').textContent = who; setHint('');
    await openMic();
    try {
      const turn = await api('POST', `/api/calls/${callId}/answer`);
      await runTurn(turn);
    } catch (e) {
      toast(e.message, true);
      endCall(e.status === 409 ? 'That call is no longer ringing.' : 'Could not answer.');
    }
  }

  async function hangup(notify) {
    const id = C.call;
    if (!id) return;
    interruptSpeech(); stopListening();
    if (notify) { try { await api('POST', `/api/calls/${id}/hangup`); } catch (e) { /* ignore */ } }
    endCall('You hung up.');
  }

  function endCall(msg) {
    interruptSpeech(); stopListening(); closeMic();
    C.call = null; C.busy = false; C.lastTurn = null;
    toast(msg);
    $('incall').classList.add('hidden'); $('idle').classList.remove('hidden');
    poll();
  }

  window.addEventListener('pagehide', () => {
    if (C.call && KP.token) {
      try { fetch(`/api/calls/${C.call}/hangup`, { method: 'POST', keepalive: true, headers: { 'X-Admin-Token': KP.token } }); } catch (e) { /* ignore */ }
    }
  });

  KP.boot().then((cfg) => {
    if (!cfg) return;
    envNote();
    poll();
    pollTimer = setInterval(poll, 1500);
  });
})();
