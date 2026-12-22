import sqlite3, json, sys
sys.path.insert(0,'/home/render-3090-tk/code/rendervideo')
import numpy as np, cv2
from veo_source import continuation as C
ROOT='/home/render-3090-tk/code/rendervideo/uploads/veo'
db=sqlite3.connect('/tmp/claude-1000/s/281335608347/scratchpad/gen_slice.db')
def small(f): return cv2.cvtColor(cv2.resize(f,(180,320),interpolation=cv2.INTER_AREA),cv2.COLOR_BGR2GRAY).astype(np.float32)
def d(a,b): return float(np.abs(small(a)-small(b)).mean())
def frames(path, idx):
    cap=cv2.VideoCapture(path); out={}; i=0
    while i<=max(idx):
        ok,f=cap.read()
        if not ok: break
        if i in idx: out[i]=f
        i+=1
    cap.release(); return out
for jid in [int(x) for x in sys.argv[1:]]:
    s,cl,img=db.execute("select settings,clips,image_path from veo_jobs where id=?",(jid,)).fetchone()
    use=[c for c in json.loads(cl) if c.get('use',True)]
    orig=C.read_image(img)
    for a,b in zip(use,use[1:]):
        if b.get('restart') or b.get('regen') or 'omni' in (b.get('model') or '').lower():
            print(jid,b['file'],'skip (join>0: restart/regen/omni)', 'restart_drift',a['qa'].get('restart_drift'),'return_drift',a['qa'].get('return_drift')); continue
        pa=f"{ROOT}/{jid}/clips/{a['file']}"; pb=f"{ROOT}/{jid}/clips/{b['file']}"
        k=a['qa']['keep_frames']
        A=frames(pa,set(range(k-8,k)))
        B=frames(pb,set(range(0,10)))
        anc=A[k-1]
        ramp=C.color_transfer(anc,orig); move=C.body_transform(anc,img)
        g=lambda f: C.apply_transfer(C.apply_move(f,move,1),*ramp,1)
        Ag={i:g(f) for i,f in A.items()}
        st=C.read_image(b['start'],(anc.shape[1],anc.shape[0]))
        sr=C.color_transfer(B[0],st)
        Bg={i:C.apply_transfer(f,*sr,1) for i,f in B.items()}
        a_steps=[d(Ag[i],Ag[i+1]) for i in range(k-8,k-1)]
        b_steps=[d(Bg[i],Bg[i+1]) for i in range(1,9)]
        print(jid,b['file'],'keep',k,'move',move is not None,
              'A_last_graded_vs_next.png %.2f'%d(Ag[k-1],st),
              'B0g_vs_next %.2f'%d(Bg[0],st),
              'seam A_last->B1 %.2f'%d(Ag[k-1],Bg[1]),'A->B2 %.2f'%d(Ag[k-1],Bg[2]),
              'A tail steps',[round(x,2) for x in a_steps],'B head steps',[round(x,2) for x in b_steps],flush=True)
