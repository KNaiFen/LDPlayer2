import {
  DEFAULT_H264_PROBE_MIME,
  LDMP_KIND_INIT,
  LDMP_KIND_KEYFRAME,
} from "./livePreviewLogic";

const MAX_PENDING_CHUNKS = 60;
const MAX_PENDING_BYTES = 4 * 1024 * 1024;
const LIVE_EDGE_DRIFT_SECONDS = 0.35;
const LIVE_EDGE_TARGET_OFFSET_SECONDS = 0.04;
const BUFFER_KEEP_BEHIND_SECONDS = 2.0;
const BUFFER_TRIM_TRIGGER_SECONDS = 5.0;

export type LiveMseCallbacks = {
  onFrameReady: (dims: { width: number; height: number }) => void;
  onError: (message: string) => void;
};

export class LiveMsePlayer {
  private readonly video: HTMLVideoElement;
  private readonly callbacks: LiveMseCallbacks;
  private mediaSource: MediaSource | null = null;
  private objectUrl: string | null = null;
  private sourceBuffer: SourceBuffer | null = null;
  private codecMime: string = DEFAULT_H264_PROBE_MIME;
  private activeInitGen = 0;
  private initPayload: Uint8Array | null = null;
  private initAppended = false;
  private waitingForKeyframe = true;
  private hasPositioned = false;
  private hasReportedFrame = false;
  private disposed = false;
  private queue: Uint8Array[] = [];
  private queueBytes = 0;

  private readonly handleVideoReady = () => {
    if (this.disposed) return;
    if (this.video.videoWidth > 0 && this.video.videoHeight > 0) {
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
      if (this.activeInitGen !== 0 && this.activeInitGen !== initGen) {
        this.teardownMediaSource();
      }
      this.activeInitGen = initGen;
      this.initPayload = payload;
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
        this.enqueue(this.initPayload);
        this.initAppended = true;
      }
    }

    this.enqueue(payload);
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
    this.video.src = objectUrl;
  }

  private enqueue(chunk: Uint8Array): void {
    if (this.queue.length >= MAX_PENDING_CHUNKS || this.queueBytes + chunk.byteLength > MAX_PENDING_BYTES) {
      this.fail("H.264 播放缓冲溢出，切换兼容模式");
      return;
    }
    this.queue.push(chunk);
    this.queueBytes += chunk.byteLength;
  }

  private onUpdateEnd(buffer: SourceBuffer): void {
    if (this.disposed || this.sourceBuffer !== buffer) return;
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
    if (!this.hasPositioned || this.video.currentTime < rangeStart) {
      this.video.currentTime = targetTime;
      this.hasPositioned = true;
    } else if (rangeEnd - this.video.currentTime > LIVE_EDGE_DRIFT_SECONDS) {
      this.video.currentTime = targetTime;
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
    if (buffer.updating || buffer.buffered.length === 0) return false;
    const earliest = buffer.buffered.start(0);
    const trimEnd = this.video.currentTime - BUFFER_KEEP_BEHIND_SECONDS;
    if (Number.isFinite(earliest) && trimEnd - earliest >= BUFFER_TRIM_TRIGGER_SECONDS) {
      try {
        buffer.remove(earliest, trimEnd);
        return true;
      } catch {
        return false;
      }
    }
    return false;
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
    this.queueBytes = Math.max(0, this.queueBytes - next.byteLength);
    try {
      const copy = new Uint8Array(next.byteLength);
      copy.set(next);
      buffer.appendBuffer(copy);
    } catch (error) {
      this.fail(error instanceof Error ? error.message : "写入 H.264 视频帧失败");
    }
  }

  private teardownMediaSource(): void {
    this.queue = [];
    this.queueBytes = 0;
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
