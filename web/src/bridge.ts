// 🎛️ PC 멀티트랙 프로그램(LiveMixPC.exe) 연결
//  브라우저는 오디오 입력을 2채널로 고정하므로, 멀티트랙(ASIO/WDM)은 PC 프로그램이 직접 받아 트랙별로 분석하고
//  수치(텍스트)만 이 화면으로 보낸다 (ws://127.0.0.1:8770/bridge). 화면은 그 수치를 분석 창 단위로 모아 AI 에 보낸다.
//  오디오는 화면의 게이트·템포·장르용 모니터(트랙 합 또는 메인 L/R)만 받고, AI 로는 보내지 않는다.
import { pushPcmInt16 } from './native';

/* eslint-disable @typescript-eslint/no-explicit-any */
export const BRIDGE_ID = 'bridge-multitrack';
export const BRIDGE_LABEL = '🎛️ 멀티트랙 (ASIO/WDM · PC 프로그램)';
export const BAND_NAMES = ['Sub', 'Low', 'Low-Mid', 'Mid', 'High-Mid', 'High'] as const;

export interface BridgeDevice { id: number | 'demo'; name: string; api: string; maxIn: number; rate: number }
export interface TrackFeat { rms: number; peak: number; crest: number; act: number; bands?: number[]; cen?: number; low80?: number; hf8k?: number; ons?: number; res?: [number, number] }
export interface TrackConf { ch: number; name: string }
export interface MtConfig { device: string; rate: number; tracks: TrackConf[]; mix: [number, number] | null; tap: 'post' | 'pre' }
export interface BridgeHello { app: string; version: string; asio: boolean; sdError: string | null; devices: BridgeDevice[]; running: boolean }

/** 이 화면이 PC 프로그램이 직접 띄운 창인지 (http://127.0.0.1:8770~8772) */
export const isPcMode = () => (location.hostname === '127.0.0.1' && /^877[0-2]$/.test(location.port)) || new URLSearchParams(location.search).get('src') === 'pc';
const bridgeUrl = () => (isPcMode() && location.protocol === 'http:' ? `ws://${location.host}/bridge` : 'ws://127.0.0.1:8770/bridge');

type Listener = () => void;

class Bridge {
  ws: WebSocket | null = null;
  connected = false;
  hello: BridgeHello | null = null;
  started: { device: string; api: string; rate: number; channels: number } | null = null;
  levels: { rms: number[]; peak: number[]; at: number } = { rms: [], peak: [], at: 0 };
  feats: { ts: number; tracks: TrackFeat[] }[] = [];
  private node: AudioWorkletNode | null = null;
  private waiters: { types: string[]; res: (m: any) => void; rej: (e: Error) => void; timer: number }[] = [];
  private listeners = new Set<Listener>();
  private auto = false;
  private retry = 0;

  on(f: Listener) { this.listeners.add(f); return () => this.listeners.delete(f); }
  private emit() { this.listeners.forEach(f => { try { f(); } catch (e) { console.warn(e); } }); }

  /** 연결 (keep=true 면 끊기면 3초마다 다시) */
  connect(keep = false) {
    this.auto = this.auto || keep;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) return;
    let ws: WebSocket;
    try { ws = new WebSocket(bridgeUrl()); } catch { this.schedule(); return; }
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    ws.onopen = () => { this.connected = true; ws.send(JSON.stringify({ t: 'hello' })); this.emit(); };
    ws.onmessage = ev => this.onMsg(ev.data);
    ws.onclose = () => {
      const was = this.connected;
      this.connected = false; this.ws = null; this.started = null;
      this.waiters.splice(0).forEach(w => { clearTimeout(w.timer); w.rej(new Error('PC 프로그램과 연결이 끊겼습니다')); });
      if (was) this.emit();
      this.schedule();
    };
    ws.onerror = () => { /* onclose 에서 처리 */ };
  }
  private schedule() {
    if (!this.auto) return;
    clearTimeout(this.retry);
    this.retry = window.setTimeout(() => this.connect(), 3000);
  }

  private onMsg(d: any) {
    if (d instanceof ArrayBuffer) { if (this.node) pushPcmInt16(this.node, d); return; }
    let m: any;
    try { m = JSON.parse(d); } catch { return; }
    if (m.t === 'lv') { this.levels = { rms: m.rms ?? [], peak: m.peak ?? [], at: performance.now() }; this.levelFns.forEach(f => f()); return; }
    if (m.t === 'feat') {
      this.feats.push({ ts: Date.now(), tracks: m.tracks ?? [] });
      while (this.feats.length > 240) this.feats.shift();
      return;
    }
    if (m.t === 'hello' || m.t === 'devices') { this.hello = m; this.emit(); }
    const i = this.waiters.findIndex(w => w.types.includes(m.t));
    if (i >= 0) { const w = this.waiters.splice(i, 1)[0]; clearTimeout(w.timer); if (m.t === 'error') w.rej(new Error(m.msg || '오류')); else w.res(m); }
  }
  private levelFns = new Set<Listener>();
  onLevels(f: Listener) { this.levelFns.add(f); return () => this.levelFns.delete(f); }

  private request(msg: any, types: string[], ms = 15000): Promise<any> {
    return new Promise((res, rej) => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) { rej(new Error('PC 프로그램(LiveMixPC)이 실행 중이 아닙니다')); return; }
      const timer = window.setTimeout(() => { const i = this.waiters.findIndex(w => w.res === res); if (i >= 0) this.waiters.splice(i, 1); rej(new Error('PC 프로그램 응답 없음')); }, ms);
      this.waiters.push({ types, res, rej, timer });
      this.ws.send(JSON.stringify(msg));
    });
  }
  async refresh() { if (this.connected) await this.request({ t: 'devices' }, ['devices'], 8000).catch(() => {}); }

  /** 캡처 시작 → { rate, channels } */
  async start(conf: MtConfig): Promise<{ rate: number; channels: number; device: string; api: string }> {
    this.feats = [];
    const dev = conf.device === 'demo' ? 'demo' : Number(conf.device);
    const m = await this.request({ t: 'start', device: dev, chans: conf.tracks.map(t => t.ch), rate: conf.rate || 0, mix: conf.mix }, ['started', 'error'], 20000);
    this.started = { device: m.device, api: m.api, rate: m.rate, channels: m.channels };
    this.emit();
    return this.started;
  }
  stop() {
    this.node = null;
    this.started = null;
    try { this.ws?.send(JSON.stringify({ t: 'stop' })); } catch { /* ignore */ }
    this.emit();
  }
  attach(node: AudioWorkletNode | null) { this.node = node; }
}

let inst: Bridge | null = null;
export const bridge = () => (inst ??= new Bridge());

// ───────── 분석 창(windowSec) 동안의 트랙 특징 모으기 ─────────
const pmean = (dbs: number[]) => dbs.length ? 10 * Math.log10(dbs.reduce((s, d) => s + Math.pow(10, d / 10), 0) / dbs.length) : -120;
const r1 = (x: number) => Math.round(x * 10) / 10;
const median = (a: number[]) => { if (!a.length) return 0; const s = [...a].sort((x, y) => x - y); return s[Math.floor(s.length / 2)]; };

export interface TrackSummary {
  track: string; inputCh: number; activePct: number; playingLevelDb: number | null; relToLoudestDb: number | null;
  peakDb: number; crestDb: number | null; bandsRelDb: Record<string, number> | null; centroidHz: number | null;
  attacksPerSec: number | null; below80HzRelDb: number | null; above8kHzRelDb: number | null;
  sustainedResonanceHz: number | null; clipSeconds: number;
}
export interface MaskingHint { a: string; b: string; band: string; levelA: number; levelB: number }

/** 트랙별 요약 + 마스킹 후보 (AI 에 보낼 텍스트 데이터) */
export function summarize(windowSec: number, tracks: TrackConf[]): { windowSec: number; seconds: number; tracks: TrackSummary[]; masking: MaskingHint[] } {
  const cut = Date.now() - windowSec * 1000;
  const fs = bridge().feats.filter(f => f.ts >= cut);
  const out: TrackSummary[] = tracks.map((t, i) => {
    const fr = fs.map(f => f.tracks[i]).filter(Boolean) as TrackFeat[];
    // 연주 중: 소리가 이어지는 시간 30% 이상이거나, 짧은 타격(스네어·탐 등)이 초당 1번 이상 또렷하게 있을 때
    const isPlaying = (x: TrackFeat) => x.act >= 0.3 || ((x.ons ?? 0) >= 1 && x.peak > -45);
    const playing = fr.filter(isPlaying);
    const act = fr.length ? playing.length / fr.length : 0;
    const lvl = playing.length ? r1(pmean(playing.map(x => x.rms))) : null;
    const withSpec = playing.filter(x => x.bands);
    const bands = withSpec.length ? Object.fromEntries(BAND_NAMES.map((b, k) => [b, r1(pmean(withSpec.map(x => x.bands![k])))])) : null;
    // 공진 후보: 같은 주파수(±4%)가 연주 중 60% 이상 계속 나타날 때만 (음정이 바뀌는 연주음은 제외)
    let res: number | null = null;
    const rs = playing.map(x => x.res?.[0]).filter((h): h is number => !!h);
    if (rs.length && playing.length >= 3) {
      const m = median(rs), near = rs.filter(h => Math.abs(h - m) / m < 0.04).length;
      if (near / playing.length >= 0.6) res = Math.round(m);
    }
    return {
      track: t.name || `Ch${t.ch}`, inputCh: t.ch, activePct: Math.round(act * 100),
      playingLevelDb: lvl, relToLoudestDb: null,
      peakDb: fr.length ? r1(Math.max(...fr.map(x => x.peak))) : -120,
      crestDb: playing.length ? r1(median(playing.map(x => x.crest))) : null,
      bandsRelDb: bands,
      centroidHz: withSpec.length ? Math.round(median(withSpec.map(x => x.cen ?? 0))) : null,
      attacksPerSec: withSpec.length ? r1(withSpec.reduce((s, x) => s + (x.ons ?? 0), 0) / withSpec.length) : null,
      below80HzRelDb: withSpec.length ? r1(median(withSpec.map(x => x.low80 ?? -120))) : null,
      above8kHzRelDb: withSpec.length ? r1(median(withSpec.map(x => x.hf8k ?? -120))) : null,
      sustainedResonanceHz: res,
      clipSeconds: fr.filter(x => x.peak >= -0.3).length,
    };
  });
  const loud = Math.max(-120, ...out.filter(t => t.activePct >= 30 && t.playingLevelDb !== null).map(t => t.playingLevelDb!));
  for (const t of out) if (t.playingLevelDb !== null && t.activePct >= 30) t.relToLoudestDb = r1(t.playingLevelDb - loud);
  // 마스킹 후보: 둘 다 연주 중이고, 같은 대역이 두 트랙 모두의 주력 대역(상위 2개)이면서 그 대역 레벨이 3dB 이내
  const masking: MaskingHint[] = [];
  const act = out.filter(t => t.activePct >= 50 && t.bandsRelDb && t.playingLevelDb !== null);
  const top2 = (t: TrackSummary) => Object.entries(t.bandsRelDb!).sort((a, b) => b[1] - a[1]).slice(0, 2).map(e => e[0]);
  for (let i = 0; i < act.length; i++) for (let j = i + 1; j < act.length; j++) {
    const A = act[i], B = act[j], ta = top2(A), tb = top2(B);
    for (const band of ['Low', 'Low-Mid', 'Mid', 'High-Mid']) {
      if (!ta.includes(band) || !tb.includes(band)) continue;
      const la = A.playingLevelDb! + A.bandsRelDb![band], lb = B.playingLevelDb! + B.bandsRelDb![band];
      if (Math.abs(la - lb) <= 3 && Math.max(la, lb) > -45) masking.push({ a: A.track, b: B.track, band, levelA: r1(la), levelB: r1(lb) });
    }
  }
  masking.sort((x, y) => Math.max(y.levelA, y.levelB) - Math.max(x.levelA, x.levelB));
  return { windowSec, seconds: fs.length, tracks: out, masking: masking.slice(0, 10) };
}
