// 网页电话：麦克风 16k PCM ⇄ 服务端 WS ⇄ 百炼 Omni realtime
// 设计成"按住说话"：按下开始推流，松开 commit，服务端要回复，音频边收边播。
(() => {
  const $ = (id) => document.getElementById(id);
  const statusEl = $('status'), logEl = $('log'), avatarEl = $('avatar');
  const startBtn = $('startBtn'), hangBtn = $('hangBtn'), talkBtn = $('talkBtn');
  const debugEl = $('debugPrompt');

  let ws = null, micCtx = null, micStream = null, processor = null, source = null;
  let playCtx = null, playAt = 0;
  let talking = false, sending = false, fullDuplex = true, vadLive = false;

  const SEND_RATE = 16000;   // 上行采样率
  const PLAY_RATE = 24000;   // 下行采样率

  function log(who, text) {
    if (!text) return;
    const cls = who === '我' ? 'me' : (who === '系统' ? 'sys' : 'who');
    const div = document.createElement('div');
    div.innerHTML = `<span class="${cls}">${who}：</span>`;
    div.appendChild(document.createTextNode(text));
    logEl.appendChild(div);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function setStatus(text) { statusEl.textContent = text; }

  function b64FromInt16(int16) {
    const bytes = new Uint8Array(int16.buffer, int16.byteOffset, int16.byteLength);
    let bin = '';
    const CHUNK = 0x8000;
    for (let i = 0; i < bytes.length; i += CHUNK) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
    }
    return btoa(bin);
  }

  function int16FromB64(b64) {
    const bin = atob(b64);
    const buf = new ArrayBuffer(bin.length);
    const view = new Uint8Array(buf);
    for (let i = 0; i < bin.length; i++) view[i] = bin.charCodeAt(i);
    return new Int16Array(buf);
  }

  // 把任意采样率的 Float32 降采样到 16k（简单线性抽取，够通话用）
  function downsample(float32, fromRate, toRate) {
    if (fromRate === toRate) return float32;
    const ratio = fromRate / toRate;
    const outLen = Math.floor(float32.length / ratio);
    const out = new Float32Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const idx = Math.floor(i * ratio);
      out[i] = float32[idx];
    }
    return out;
  }

  function stopPlayback() {
    try {
      if (activeSources.length) {
        activeSources.forEach((s) => { try { s.stop(); } catch {} });
        activeSources.length = 0;
      }
      playAt = 0;
    } catch {}
  }

  function enqueueAudio(int16) {
    if (!playCtx || !int16.length) return;
    const f32 = new Float32Array(int16.length);
    for (let i = 0; i < int16.length; i++) f32[i] = int16[i] / 32768;
    const buf = playCtx.createBuffer(1, f32.length, PLAY_RATE);
    buf.copyToChannel(f32, 0);
    const src = playCtx.createBufferSource();
    src.buffer = buf;
    src.connect(playCtx.destination);
    const now = playCtx.currentTime;
    if (playAt < now + 0.05) playAt = now + 0.05;
    src.start(playAt);
    activeSources.push(src);
    src.onended = () => {
      const i = activeSources.indexOf(src);
      if (i >= 0) activeSources.splice(i, 1);
    };
    playAt += buf.duration;
  }

  function connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    fullDuplex = $('vadMode').checked;
    ws = new WebSocket(`${proto}://${location.host}/api/call/ws?mode=${fullDuplex ? 'vad' : 'ptt'}`);
    ws.binaryType = 'arraybuffer';

    ws.onopen = () => setStatus('已连接，准备麦克风…');
    ws.onclose = () => { setStatus('通话已结束'); cleanup(); };
    ws.onerror = () => setStatus('连接出错');

    ws.onmessage = (event) => {
      let msg;
      try { msg = JSON.parse(event.data); } catch { return; }
      switch (msg.type) {
        case 'ready':
          setStatus(`已接通（${msg.model} / ${msg.mode === 'vad' ? '免提全双工' : '按住说话'}）`);
          startBtn.disabled = true;
          hangBtn.disabled = false;
          avatarEl.classList.add('live');
          if (msg.mode === 'vad') {
            // 全双工：连上就开始持续推流（含静音帧，VAD 靠它判断句尾）
            vadLive = true; sending = true;
            talkBtn.disabled = true;
            talkBtn.textContent = '免提模式：直接说话即可';
            log('系统', '已进入免提模式，直接说话，她说完你随时可以插话。');
          } else {
            talkBtn.disabled = false;
            log('系统', '按住"按住说话"说完松开，她就会回你。');
          }
          break;
        case 'audio':
          if (msg.data) enqueueAudio(int16FromB64(msg.data));
          break;
        case 'input_audio_buffer.speech_started':
          // 用户插话：立刻掐掉正在播的声音（真·全双工打断）
          if (fullDuplex) stopPlayback();
          setStatus('在听你说…');
          break;
        case 'input_audio_buffer.speech_stopped':
          setStatus('她正在想…');
          break;
        case 'response.audio_transcript.delta':
        case 'response.text.delta':
          pendingBot += msg.delta || '';
          break;
        case 'conversation.item.input_audio_transcription.completed':
          log('我', msg.transcript || '');
          break;
        case 'done':
          if (pendingBot.trim()) log('角色', pendingBot.trim());
          pendingBot = '';
          if (fullDuplex) setStatus('免提中，直接说话');
          break;
        case 'error':
          setStatus('出错：' + ((msg.error && msg.error.message) || '未知'));
          log('系统', (msg.error && msg.error.message) || '');
          break;
        default:
          break;
      }
    };
  }

  let pendingBot = '';
  const activeSources = [];

  async function openMic() {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      video: false,
    });
    micCtx = new (window.AudioContext || window.webkitAudioContext)();
    source = micCtx.createMediaStreamSource(micStream);
    processor = micCtx.createScriptProcessor(2048, 1, 1);
    processor.onaudioprocess = (e) => {
      if (!sending || !ws || ws.readyState !== WebSocket.OPEN) return;
      const input = e.inputBuffer.getChannelData(0);
      const ds = downsample(input, micCtx.sampleRate, SEND_RATE);
      const int16 = new Int16Array(ds.length);
      for (let i = 0; i < ds.length; i++) {
        const s = Math.max(-1, Math.min(1, ds[i]));
        int16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      ws.send(JSON.stringify({ type: 'audio', data: b64FromInt16(int16) }));
    };
    // 0 增益节点：ScriptProcessor 必须连到 destination 才会回调，但不能把麦克风原声放出来（会啸叫）
    const mute = micCtx.createGain();
    mute.gain.value = 0;
    source.connect(processor);
    processor.connect(mute);
    mute.connect(micCtx.destination);
    playCtx = new (window.AudioContext || window.webkitAudioContext)();
    playAt = 0;
  }

  function startTalk() {
    if (fullDuplex) return;
    if (talking || !ws || ws.readyState !== WebSocket.OPEN) return;
    talking = true; sending = true;
    talkBtn.classList.add('talking');
    talkBtn.textContent = '松开结束';
  }

  function stopTalk() {
    if (fullDuplex || !talking) return;
    talking = false; sending = false;
    talkBtn.classList.remove('talking');
    talkBtn.textContent = '按住说话';
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'commit' }));
  }

  function cleanup() {
    try { if (processor) processor.disconnect(); } catch {}
    try { if (source) source.disconnect(); } catch {}
    try { if (micStream) micStream.getTracks().forEach((t) => t.stop()); } catch {}
    try { if (micCtx) micCtx.close(); } catch {}
    try { if (playCtx) playCtx.close(); } catch {}
    processor = source = micStream = micCtx = playCtx = null;
    talking = sending = false;
    startBtn.disabled = false;
    hangBtn.disabled = true;
    talkBtn.disabled = true;
    avatarEl.classList.remove('live');
  }

  // 进页面先问后端默认配置（模式/音色），页面控件跟着走
  async function loadCallConfig() {
    try {
      const res = await fetch('/api/call/config');
      if (!res.ok) return;
      const cfg = await res.json();
      if (cfg && cfg.mode) $('vadMode').checked = cfg.mode === 'vad';
      if (cfg) setStatus(`待机（${cfg.model || ''} / ${cfg.voice || ''}）`);
    } catch {}
  }

  // 调试面板：展示本次通话实际下发的 instructions / session
  async function loadCallDebug() {
    if (!debugEl) return;
    debugEl.textContent = '加载中…';
    try {
      const res = await fetch('/api/call/debug');
      const data = await res.json();
      if (!data.ok) {
        debugEl.textContent = '读取失败：' + (data.error || '未知错误');
        return;
      }
      const blocks = [];
      if (data.instructions) blocks.push('【Instructions】\n' + data.instructions);
      if (data.session) blocks.push('【Session】\n' + JSON.stringify(data.session, null, 2));
      debugEl.textContent = blocks.join('\n\n') || '（空）';
    } catch (err) {
      debugEl.textContent = '读取失败：' + err.message;
    }
  }
  loadCallConfig();
  loadCallDebug();

  startBtn.addEventListener('click', async () => {
    loadCallDebug();
    try {
      await openMic();
      connect();
    } catch (err) {
      setStatus('拿不到麦克风：' + err.message);
    }
  });

  hangBtn.addEventListener('click', () => {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'hangup' }));
    if (ws) ws.close();
    cleanup();
  });

  const down = (e) => { e.preventDefault(); startTalk(); };
  const up = (e) => { e.preventDefault(); stopTalk(); };
  talkBtn.addEventListener('mousedown', down);
  talkBtn.addEventListener('mouseup', up);
  talkBtn.addEventListener('mouseleave', () => { if (talking) stopTalk(); });
  talkBtn.addEventListener('touchstart', down, { passive: false });
  talkBtn.addEventListener('touchend', up, { passive: false });
})();
