"""Decode the CRY8302 preview independently of the other cameras."""

import os
import struct
import sys
import time


def main(host):
    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = 'rtsp_transport;tcp'
    import cv2

    capture = cv2.VideoCapture(f'rtsp://{host}:8554/live/stream', cv2.CAP_FFMPEG,
                               [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 4000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
    source_fps = capture.get(cv2.CAP_PROP_FPS)
    interval = 0 if 0 < source_fps <= 25 else 1 / 25
    next_frame_at = time.monotonic()
    output = sys.stdout.buffer
    try:
        while capture.isOpened():
            ok, frame = capture.read()
            if not ok:
                return
            now = time.monotonic()
            if interval:
                if now < next_frame_at:
                    continue
                next_frame_at = now + interval - (now - next_frame_at) % interval
            height, width = frame.shape[:2]
            if width > 840:
                frame = cv2.resize(frame, (840, max(1, round(height * 840 / width))), interpolation=cv2.INTER_AREA)
            ok, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 72])
            if ok:
                output.write(struct.pack('>I', jpeg.size))
                output.write(jpeg)
                output.flush()
    except BrokenPipeError:
        pass
    finally:
        capture.release()


if __name__ == '__main__':
    main(sys.argv[1])
