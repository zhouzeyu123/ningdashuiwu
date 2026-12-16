'use strict';

class MegaphoneCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frameSize = Math.round(sampleRate / 50);
    this.frame = new Float32Array(this.frameSize);
    this.used = 0;
  }

  process(inputs) {
    const samples = inputs[0]?.[0];
    if (!samples) return true;

    let offset = 0;
    while (offset < samples.length) {
      const count = Math.min(samples.length - offset, this.frameSize - this.used);
      this.frame.set(samples.subarray(offset, offset + count), this.used);
      offset += count;
      this.used += count;
      if (this.used === this.frameSize) {
        this.port.postMessage(this.frame, [this.frame.buffer]);
        this.frame = new Float32Array(this.frameSize);
        this.used = 0;
      }
    }
    return true;
  }
}

registerProcessor('megaphone-capture', MegaphoneCapture);
