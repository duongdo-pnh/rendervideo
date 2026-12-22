import sys
sys.path.insert(0, '/home/render-3090-tk/code/rendervideo')
import cv2
from veo_source import face_id
ROOT = '/home/render-3090-tk/code/rendervideo/uploads/veo'
orig = f'{ROOT}/41/input.jpg'
def frame(p, idx):
    cap = cv2.VideoCapture(p); n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.set(cv2.CAP_PROP_POS_FRAMES, idx if idx >= 0 else n + idx); ok, f = cap.read(); cap.release(); return f
print('available', face_id.available())
for spec in sys.argv[1:]:
    c, i = spec.split('@'); f = frame(f'{ROOT}/{c}.mp4', int(i))
    print(spec, face_id.similarity(f, orig))
