import sys; sys.path.insert(0, '/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline')
import numpy as np, cv2
from measure import thumb, read_clip_thumbs
R='/home/render-3090-tk/code/rendervideo/uploads/veo/29/'
cap=cv2.VideoCapture(R+'source.mp4'); T=[]
while True:
    ok,f=cap.read()
    if not ok: break
    T.append(thumb(f))
T=np.array(T)
cl=[read_clip_thumbs(R+f'clips/clip_0{i}.mp4',200) for i in (1,2,3)]
for t in range(80,220,6):
    out=[]
    for c in cl:
        s=T[t]@c.T/c.shape[1]; out.append((int(s.argmax()), round(float(s.max()),3)))
    print(t,out)
# how similar are clip1 frame k and clip2 frames?
s=cl[0]@cl[1].T/cl[0].shape[1]
print('clip1 f100 vs clip2 best', s[100].argmax(), s[100].max(), ' clip1 f188 vs clip2 best', s[188].argmax(), s[188].max())
