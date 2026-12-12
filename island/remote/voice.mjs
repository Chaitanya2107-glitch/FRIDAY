const RATE = 16000;
const LIMIT_SECONDS = 15;
const HINT = 'Hold to talk, then release to send. Your laptop transcribes clips up to 15 seconds.';

async function encodeClip(media) {
  const decoded = await new OfflineAudioContext(1, 1, RATE).decodeAudioData(await media.arrayBuffer());
  const frames = Math.min(decoded.length, LIMIT_SECONDS * RATE);
  const wav = new DataView(new ArrayBuffer(44 + frames * 2));
  for (const [offset, label] of [[0, 'RIFF'], [8, 'WAVEfmt '], [36, 'data']]) {
    for (let i = 0; i < label.length; i++) wav.setUint8(offset + i, label.charCodeAt(i));
  }
  wav.setUint32(4, wav.byteLength - 8, true);
  wav.setUint32(16, 16, true);
  wav.setUint16(20, 1, true);
  wav.setUint16(22, 1, true);
  wav.setUint32(24, RATE, true);
  wav.setUint32(28, RATE * 2, true);
  wav.setUint16(32, 2, true);
  wav.setUint16(34, 16, true);
  wav.setUint32(40, frames * 2, true);
  const channels = Array.from({ length: decoded.numberOfChannels }, (_, i) => decoded.getChannelData(i));
  for (let i = 0; i < frames; i++) {
    const sample = Math.max(-1, Math.min(1, channels.reduce((sum, channel) => sum + channel[i], 0) / channels.length));
    wav.setInt16(44 + i * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
  }
  const bytes = new Uint8Array(wav.buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(binary);
}

const closeAudio = context => { if (context) void context.close().catch(() => {}); };
const stopTracks = stream => stream?.getTracks().forEach(track => track.stop());

export function setupVoice(send) {
  const button = document.querySelector('#talk');
  const info = document.querySelector('#voice-info');
  const speak = document.querySelector('#speak');
  const play = document.querySelector('#play-reply');
  const supported = Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder && window.OfflineAudioContext);
  const setting = 'friday-phone-spoken-replies';
  let capture, playback;

  try { speak.checked = localStorage.getItem(setting) === 'on'; } catch { /* Storage can be disabled. */ }
  info.textContent = supported ? HINT : 'Microphone recording is unavailable here. You can still type to FRIDAY.';
  const showRecording = recording => {
    button.classList.toggle('recording', recording);
    button.setAttribute('aria-pressed', String(recording));
  };
  function stopPlayback() {
    if (playback) closeAudio(playback.context);
    playback = null;
    play.hidden = true;
  }
  speak.onchange = () => {
    if (!speak.checked) stopPlayback();
    try { localStorage.setItem(setting, speak.checked ? 'on' : 'off'); } catch { /* Keep the session preference. */ }
  };

  function cleanup(clip) {
    clearTimeout(clip.timer);
    const recorder = clip.recorder;
    if (recorder) {
      recorder.ondataavailable = recorder.onstop = recorder.onerror = null;
      if (recorder.state !== 'inactive') recorder.stop();
      clip.recorder = null;
    }
    stopTracks(clip.stream);
    clip.stream = null;
    clip.parts.length = 0;
    closeAudio(clip.output);
    clip.output = null;
  }
  function cancel(message = HINT) {
    if (capture) {
      const clip = capture;
      capture = null;
      clip.abort.abort();
      cleanup(clip);
      showRecording(false);
      info.textContent = message;
    }
    stopPlayback();
  }
  function playReply(reply) {
    if (playback !== reply || !speak.checked || document.hidden) return;
    const source = reply.context.createBufferSource();
    source.buffer = reply.buffer;
    source.connect(reply.context.destination);
    source.onended = () => { if (playback === reply) stopPlayback(); };
    play.hidden = true;
    source.start();
  }
  play.onclick = async () => {
    const reply = playback;
    if (!reply) return;
    try {
      await reply.context.resume();
      playReply(reply);
    } catch {
      stopPlayback();
      info.textContent = 'This phone could not play the reply.';
    }
  };

  async function finish(clip) {
    try {
      const media = new Blob(clip.parts, { type: clip.recorder.mimeType });
      clip.parts.length = 0;
      if (!media.size) throw Error('No sound was recorded. Hold to talk and try again.');
      const audio = await encodeClip(media);
      if (capture !== clip) return;
      const reply = await send(audio, clip.speak && speak.checked, clip.abort.signal);
      if (capture !== clip) return;
      info.textContent = HINT;
      if (reply && clip.output && speak.checked) {
        try {
          const wave = Uint8Array.from(atob(reply), byte => byte.charCodeAt(0));
          const buffer = await clip.output.decodeAudioData(wave.buffer);
          if (capture !== clip || !speak.checked) return;
          playback = { context: clip.output, buffer };
          clip.output = null;
          if (playback.context.state === 'running') playReply(playback);
          else play.hidden = false;
        } catch {
          info.textContent = 'This phone could not play the reply.';
        }
      }
    } catch (error) {
      if (capture === clip) info.textContent = error instanceof Error ? error.message : 'Voice clip could not be sent.';
    } finally {
      if (capture === clip) {
        capture = null;
        cleanup(clip);
      }
    }
  }
  function release() {
    const clip = capture;
    if (!clip || clip.released) return;
    if (clip.recorder?.state !== 'recording') { cancel(); return; }
    clip.released = true;
    clip.speak = speak.checked && Boolean(window.AudioContext);
    if (clip.speak) {
      try {
        clip.output = new AudioContext();
        void clip.output.resume().catch(() => {});
      } catch { clip.speak = false; }
    }
    clearTimeout(clip.timer);
    clip.recorder.stop();
    stopTracks(clip.stream);
    clip.stream = null;
    showRecording(false);
    info.textContent = 'Transcribing on your laptop…';
  }
  async function start() {
    if (capture || button.disabled || document.hidden) return;
    stopPlayback();
    const clip = { abort: new AbortController(), parts: [] };
    capture = clip;
    info.textContent = 'Opening microphone…';
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 }, video: false });
      if (capture !== clip) { stopTracks(stream); return; }
      clip.stream = stream;
      const recorder = clip.recorder = new MediaRecorder(stream);
      recorder.ondataavailable = event => { if (event.data.size) clip.parts.push(event.data); };
      recorder.onstop = () => { if (clip.released) void finish(clip); else cancel('Microphone recording ended.'); };
      recorder.onerror = () => cancel('Microphone recording failed. You can still type to FRIDAY.');
      recorder.start();
      clip.timer = setTimeout(release, LIMIT_SECONDS * 1000);
      showRecording(true);
      info.textContent = 'Recording… Release to send.';
    } catch {
      if (capture === clip) cancel('Microphone unavailable or permission denied. You can still type to FRIDAY.');
    }
  }
  button.onpointerdown = event => {
    if (!event.isPrimary || event.button !== 0) return;
    button.setPointerCapture(event.pointerId);
    void start();
  };
  button.onpointerup = release;
  button.onpointercancel = () => cancel();
  button.onlostpointercapture = () => { if (capture && !capture.released) cancel(); };
  button.oncontextmenu = event => event.preventDefault();
  const talkKey = event => event.key === ' ' || event.key === 'Enter';
  button.onkeydown = event => {
    if (!talkKey(event)) return;
    event.preventDefault();
    if (!event.repeat) void start();
  };
  button.onkeyup = event => { if (talkKey(event)) { event.preventDefault(); release(); } };
  button.onblur = () => { if (capture?.recorder && !capture.released) cancel(); };
  button.onclick = event => { if (event.detail === 0) { if (capture) release(); else void start(); } };
  document.addEventListener('visibilitychange', () => { if (document.hidden) cancel(); });
  window.addEventListener('pagehide', () => cancel());
  return { enable: available => { button.disabled = !supported || !available; }, cancel };
}
