import {
  DEFAULT_FMP4_TIMESCALE,
  DEFAULT_H264_PROBE_MIME,
  LDMP_KIND_INIT,
  LDMP_KIND_KEYFRAME,
  parseFmp4DecodeTimeSeconds,
  parseFmp4Timescale,
  selectSafeKeyframeTrimEnd,
} from "./livePreviewLogic";

const MAX_PENDING_CHUNKS = 60;
const MAX_PENDING_BYTES = 4 * 1024 * 1024;
const MAX_STALLED_MEDIA_APPENDS = 12;
const BUFFERED_PROGRESS_EPSILON_SECONDS = 0.0005;
const LIVE_EDGE_CATCHUP_START_SECONDS = 0.30;
const LIVE_EDGE_CATCHUP_FAST_SECONDS = 0.80;
const LIVE_EDGE_KEYFRAME_JUMP_SECONDS = 1.50;
const LIVE_EDGE_HARD_SEEK_SECONDS = 6.0;
const LIVE_EDGE_CATCHUP_STOP_SECONDS = 0.12;
const LIVE_EDGE_TARGET_OFFSET_SECONDS = 0.04;
const BUFFER_KEEP_BEHIND_SECONDS = 2.0;
const BUFFER_TRIM_TRIGGER_SECONDS = 5.0;
const KEYFRAME_TRIM_EPSILON_SECONDS = 0.01;

type QueuedChunk = {
  data: Uint8Array;
  keyframePts: number | null;
  isMedia: boolean;
};

export type LiveMseCallbacks = {
  onFrameReady: (dims: { width: number; height: number }) => void;
  onInitGenerationChange: () => void;
  onError: (message: string) => void;
};

export class LiveMsePlayer {
  private readonly video: HTMLVideoElement;
  private readonly callbacks: LiveMseCallbacks;
  private mediaSource: MediaSource | null = null;
  private objectUrl: string | null = null;
  private sourceBuffer: SourceBuffer | null = null;
  private codecMime: string = DEFAULT_H264_PROBE_MIME;
  private timescale = DEFAULT_FMP4_TIMESCALE;
  private activeInitGen = 0;
  private initPayload: Uint8Array | null = null;
  private initAppended = false;
  private waitingForKeyframe = true;
  private hasPositioned = false;
  private hasReportedFrame = false;
  private disposed = false;
  private queue: QueuedChunk[] = [];
  private queueBytes = 0;
  private inFlightKeyframePts: number | null = null;
  private inFlightIsMedia = false;
  private lastObservedBufferedEnd: number | null = null;
  private stalledMediaAppends = 0;
  private appendedKeyframeTimes: number[] = [];

  private readonly handleVideoReady = () => {
    if (this.disposed || !this.mediaSource || this.waitingForKeyframe) return;
    if (this.video.readyState >= 2 && this.video.videoWidth > 0 && this.video.videoHeight > 0) {
      this.hasReportedFrame = true;
      this.callbacks.onFrameReady({
        width: this.video.videoWidth,
        height: this.video.videoHeight,
      });
    }
  };

  private readonly handleVideoError = () => {
    if (this.disposed) return;
    const code = this.video.error?.code;
    this.fail(code ? `H.264 视频解码失败 (code ${code})` : "H.264 视频解码失败");
  };

  constructor(video: HTMLVideoElement, callbacks: LiveMseCallbacks) {
    this.video = video;
    this.callbacks = callbacks;
    this.video.addEventListener("loadeddata", this.handleVideoReady);
    this.video.addEventListener("resize", this.handleVideoReady);
    this.video.addEventListener("playing", this.handleVideoReady);
    this.video.addEventListener("error", this.handleVideoError);
  }

  setCodecMime(mime: string | null | undefined): void {
    if (this.disposed || !mime || mime === this.codecMime) return;
    this.codecMime = mime;
  }

  pushPacket(kind: 1 | 2 | 3, initGen: number, payload: Uint8Array): void {
    if (this.disposed) return;
    if (kind === LDMP_KIND_INIT) {
      const repeatedInit = this.activeInitGen === initGen && this.initPayload !== null;
      if (this.activeInitGen !== initGen || repeatedInit) {
        if (this.initPayload !== null) this.teardownMediaSource();
        this.hasReportedFrame = false;
        this.callbacks.onInitGenerationChange();
      }
      this.activeInitGen = initGen;
      this.initPayload = payload;
      this.timescale = parseFmp4Timescale(payload);
      this.initAppended = false;
      this.waitingForKeyframe = true;
      this.ensureMediaSource();
      return;
    }

    if (initGen !== this.activeInitGen || !this.initPayload) {
      return;
    }

    if (this.waitingForKeyframe) {
      if (kind !== LDMP_KIND_KEYFRAME) {
        return;
      }
      this.waitingForKeyframe = false;
      if (!this.initAppended) {
        this.enqueue(this.initPayload, null, false);
        this.initAppended = true;
      }
    }

    const keyframePts = kind === LDMP_KIND_KEYFRAME
      ? parseFmp4DecodeTimeSeconds(payload, this.timescale)
      : null;
    this.enqueue(payload, keyframePts, true);
    this.pump();
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.video.removeEventListener("loadeddata", this.handleVideoReady);
    this.video.removeEventListener("resize", this.handleVideoReady);
    this.video.removeEventListener("playing", this.handleVideoReady);
    this.video.removeEventListener("error", this.handleVideoError);
    this.teardownMediaSource();
  }

  private ensureMediaSource(): void {
    if (this.disposed || this.mediaSource) return;
    if (typeof MediaSource === "undefined") {
      this.fail("当前浏览器不支持 MSE 硬件解码");
      return;
    }
    const mime = this.codecMime || DEFAULT_H264_PROBE_MIME;
    if (!MediaSource.isTypeSupported(mime)) {
      this.fail(`浏览器不支持当前编码格式 (${mime})`);
      return;
    }

    const mediaSource = new MediaSource();
    const objectUrl = URL.createObjectURL(mediaSource);
    this.mediaSource = mediaSource;
    this.objectUrl = objectUrl;
    this.hasPositioned = false;

    const onSourceOpen = () => {
      if (this.disposed || this.mediaSource !== mediaSource) return;
      try {
        const buffer = mediaSource.addSourceBuffer(mime);
        buffer.mode = "segments";
        buffer.addEventListener("updateend", () => this.onUpdateEnd(buffer));
        buffer.addEventListener("error", () => {
          if (!this.disposed && this.sourceBuffer === buffer) {
            this.fail("H.264 媒体缓冲区异常");
          }
        });
        this.sourceBuffer = buffer;
        this.pump();
      } catch (error) {
        this.fail(error instanceof Error ? error.message : "初始化 H.264 缓冲区失败");
      }
    };

    mediaSource.addEventListener("sourceopen", onSourceOpen, { once: true });
    mediaSource.addEventListener("sourceclose", () => {
      if (this.mediaSource === mediaSource) {
        this.fail("H.264 媒体源意外关闭");
      }
    });
    this.video.src = objectUrl;
  }

  private enqueue(data: Uint8Array, keyframePts: number | null, isMedia: boolean): void {
    if (this.queue.length >= MAX_PENDING_CHUNKS || this.queueBytes + data.byteLength > MAX_PENDING_BYTES) {
      this.fail("H.264 播放缓冲溢出，切换兼容模式");
      return;
    }
    this.queue.push({ data, keyframePts, isMedia });
    this.queueBytes += data.byteLength;
  }

  private recordAppendedKeyframe(pts: number): void {
    if (!Number.isFinite(pts) || pts < 0) return;
    const prev = this.appendedKeyframeTimes[this.appendedKeyframeTimes.length - 1];
    if (prev !== undefined && Math.abs(pts - prev) < 0.001) return;
    this.appendedKeyframeTimes.push(pts);
    if (prev !== undefined && pts < prev) {
      this.appendedKeyframeTimes.sort((a, b) => a - b);
    }
  }

  private findLatestKeyframeInRange(afterTime: number, rangeStart: number, rangeEnd: number): number | null {
    for (let i = this.appendedKeyframeTimes.length - 1; i >= 0; i -= 1) {
      const kf = this.appendedKeyframeTimes[i];
      if (kf > afterTime && kf >= rangeStart - 0.005 && kf <= rangeEnd) {
        return kf;
      }
    }
    return null;
  }

  private setPlaybackRate(rate: number): void {
    if (Math.abs(this.video.playbackRate - rate) > 0.01) {
      this.video.playbackRate = rate;
    }
  }

  private onUpdateEnd(buffer: SourceBuffer): void {
    if (this.disposed || this.sourceBuffer !== buffer) return;
    const completedMediaAppend = this.inFlightIsMedia;
    this.inFlightIsMedia = false;
    if (this.inFlightKeyframePts !== null) {
      this.recordAppendedKeyframe(this.inFlightKeyframePts);
      this.inFlightKeyframePts = null;
    }
    if (completedMediaAppend) {
      const rangeEnd = buffer.buffered.length > 0
        ? buffer.buffered.end(buffer.buffered.length - 1)
        : null;
      if (
        rangeEnd !== null
        && Number.isFinite(rangeEnd)
        && (this.lastObservedBufferedEnd === null || rangeEnd > this.lastObservedBufferedEnd + BUFFERED_PROGRESS_EPSILON_SECONDS)
      ) {
        this.lastObservedBufferedEnd = rangeEnd;
        this.stalledMediaAppends = 0;
      } else {
        this.stalledMediaAppends += 1;
        if (this.stalledMediaAppends >= MAX_STALLED_MEDIA_APPENDS) {
          this.fail("H.264 画面缓冲停滞，切换兼容模式");
          return;
        }
      }
    }
    this.syncLiveEdge(buffer);
    if (this.tryTrimBuffer(buffer)) {
      return;
    }
    this.pump();
  }

  private syncLiveEdge(buffer: SourceBuffer): void {
    if (buffer.updating || buffer.buffered.length === 0) return;
    const lastIndex = buffer.buffered.length - 1;
    const rangeStart = buffer.buffered.start(lastIndex);
    const rangeEnd = buffer.buffered.end(lastIndex);
    if (!Number.isFinite(rangeStart) || !Number.isFinite(rangeEnd) || rangeEnd <= rangeStart) {
      return;
    }

    const targetTime = !this.hasPositioned && rangeEnd - rangeStart <= 0.15
      ? rangeStart
      : Math.max(rangeStart, rangeEnd - LIVE_EDGE_TARGET_OFFSET_SECONDS);

    if (!this.video.seeking) {
      if (!this.hasPositioned || this.video.currentTime < rangeStart - 0.05) {
        this.video.currentTime = targetTime;
        this.setPlaybackRate(1.0);
        this.hasPositioned = true;
      } else {
        const drift = rangeEnd - this.video.currentTime;
        if (drift > LIVE_EDGE_KEYFRAME_JUMP_SECONDS) {
          const newerKeyframe = this.findLatestKeyframeInRange(this.video.currentTime + 0.05, rangeStart, rangeEnd);
          if (newerKeyframe !== null) {
            this.video.currentTime = newerKeyframe;
            this.setPlaybackRate(1.0);
          } else if (drift > LIVE_EDGE_HARD_SEEK_SECONDS) {
            this.video.currentTime = targetTime;
            this.setPlaybackRate(1.0);
          } else {
            this.setPlaybackRate(1.5);
          }
        } else if (drift > LIVE_EDGE_CATCHUP_FAST_SECONDS) {
          this.setPlaybackRate(1.25);
        } else if (drift > LIVE_EDGE_CATCHUP_START_SECONDS) {
          this.setPlaybackRate(1.12);
        } else if (drift <= LIVE_EDGE_CATCHUP_STOP_SECONDS) {
          this.setPlaybackRate(1.0);
        }
      }
    }

    if (this.video.paused) {
      void this.video.play().catch(() => {
        // Muted autoplay should succeed; ignore transient interruption errors.
      });
    }
    if (!this.hasReportedFrame && this.video.videoWidth > 0 && this.video.videoHeight > 0) {
      this.handleVideoReady();
    }
  }

  private tryTrimBuffer(buffer: SourceBuffer): boolean {
    if (buffer.updating || buffer.buffered.length === 0 || this.video.seeking) return false;
    const earliest = buffer.buffered.start(0);
    const trim = selectSafeKeyframeTrimEnd({
      earliest,
      currentTime: this.video.currentTime,
      keyframeTimes: this.appendedKeyframeTimes,
      keepBehindSeconds: BUFFER_KEEP_BEHIND_SECONDS,
      minTriggerSeconds: BUFFER_TRIM_TRIGGER_SECONDS,
      safetyEpsilonSeconds: KEYFRAME_TRIM_EPSILON_SECONDS,
    });
    if (!trim) return false;
    try {
      // Only remove completed GOPs strictly before an already-appended IDR; removing
      // mid-GOP causes MSE to wipe the active GOP and silently drop subsequent P-frames.
      buffer.remove(earliest, trim.trimEnd);
      this.appendedKeyframeTimes = this.appendedKeyframeTimes.filter((t) => t >= trim.nextStartKeyframe - 0.001);
      return true;
    } catch {
      return false;
    }
  }

  private pump(): void {
    const buffer = this.sourceBuffer;
    const mediaSource = this.mediaSource;
    if (
      this.disposed
      || !buffer
      || !mediaSource
      || mediaSource.readyState !== "open"
      || buffer.updating
      || this.queue.length === 0
    ) {
      return;
    }
    const next = this.queue.shift();
    if (!next) return;
    this.queueBytes = Math.max(0, this.queueBytes - next.data.byteLength);
    try {
      const copy = new Uint8Array(next.data.byteLength);
      copy.set(next.data);
      this.inFlightKeyframePts = next.keyframePts;
      this.inFlightIsMedia = next.isMedia;
      buffer.appendBuffer(copy);
    } catch (error) {
      this.inFlightKeyframePts = null;
      this.inFlightIsMedia = false;
      this.fail(error instanceof Error ? error.message : "写入 H.264 视频帧失败");
    }
  }

  private teardownMediaSource(): void {
    this.queue = [];
    this.queueBytes = 0;
    this.inFlightKeyframePts = null;
    this.inFlightIsMedia = false;
    this.lastObservedBufferedEnd = null;
    this.stalledMediaAppends = 0;
    this.appendedKeyframeTimes = [];
    this.sourceBuffer = null;
    this.initAppended = false;
    this.waitingForKeyframe = true;
    this.hasPositioned = false;
    const mediaSource = this.mediaSource;
    this.mediaSource = null;
    if (mediaSource && mediaSource.readyState === "open") {
      try {
        mediaSource.endOfStream();
      } catch {
        // Ignore endOfStream failures during teardown.
      }
    }
    try {
      this.video.pause();
      this.video.playbackRate = 1.0;
      this.video.removeAttribute("src");
      this.video.load();
    } catch {
      // Ignore video reset errors during unmount.
    }
    if (this.objectUrl) {
      URL.revokeObjectURL(this.objectUrl);
      this.objectUrl = null;
    }
  }

  private fail(message: string): void {
    if (this.disposed) return;
    this.teardownMediaSource();
    this.callbacks.onError(message);
  }
}
