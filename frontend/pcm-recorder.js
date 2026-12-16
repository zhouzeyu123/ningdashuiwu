// PCM 录音 AudioWorklet - 精简稳定版
// 重采样到 16kHz 16bit PCM 单声道，发给主线程。

class PCMRecorder extends AudioWorklet {
  constructor(options) {
    super();
    this._buf = [];
    this._sr = (options && options.processorOptions && options.processorOptions.sampleRate) || 48000;
    this.port.onmessage = function(e) {
      if (e.data && e.data.type === 'stop') {
        this._flush();
      }
    }.bind(this);
  }

  _flush() {
    if (this._buf.length === 0) return;
    var n = 0, i;
    for (i = 0; i < this._buf.length; i++) n += this._buf[i].length;
    var merged = new Float32Array(n);
    var off = 0;
    for (i = 0; i < this._buf.length; i++) {
      merged.set(this._buf[i], off);
      off += this._buf[i].length;
    }
    this._buf = [];
    // 重采样到 16k
    var ratio = 16000 / this._sr;
    var outLen = Math.floor(merged.length * ratio);
    var rs = new Float32Array(outLen);
    for (i = 0; i < outLen; i++) {
      var si = i / ratio;
      var i0 = Math.floor(si);
      var i1 = Math.min(i0 + 1, merged.length - 1);
      var f = si - i0;
      rs[i] = merged[i0] * (1 - f) + merged[i1] * f;
    }
    // 转 16bit PCM
    var pcm16 = new Int16Array(rs.length);
    for (i = 0; i < rs.length; i++) {
      var s = rs[i];
      if (s > 1) s = 1;
      if (s < -1) s = -1;
      pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
    }
    this.port.postMessage({ type: 'pcm', data: pcm16.buffer }, [pcm16.buffer]);
  }

  process(inputs) {
    var input = inputs[0];
    if (input && input[0]) {
      this._buf.push(new Float32Array(input[0]));
      var threshold = Math.floor(this._sr * 0.2);
      var total = 0, i;
      for (i = 0; i < this._buf.length; i++) total += this._buf[i].length;
      if (total >= threshold) {
        this._flush();
      }
    }
    return true;
  }
}

registerProcessor('pcm-recorder', PCMRecorder);
