import sqlite3, json, sys
import numpy as np, cv2
ROOT='/home/render-3090-tk/code/rendervideo/uploads/veo'
db=sqlite3.connect('/tmp/claude-1000/s/281335608347/scratchpad/gen_slice.db')
def small(f): return cv2.cvtColor(cv2.resize(f,(180,320),interpolation=cv2.INTER_AREA),cv2.COLOR_BGR2GRAY).astype(np.float32)
def sharp(f):
    h,w=f.shape[:2]; c=f[h//8:h//2, w//4:3*w//4]  # upper-centre (face/torso)
    return float(cv2.Laplacian(cv2.cvtColor(c,cv2.COLOR_BGR2GRAY),cv2.CV_64F).var())
def lab(f):
    s=cv2.resize(f,(90,160),interpolation=cv2.INTER_AREA); return cv2.cvtColor(s,cv2.COLOR_BGR2LAB).reshape(-1,3).astype(np.float32).mean(0)
def read(path, want):
    cap=cv2.VideoCapture(path); out={}; i=0; steps=[]; prev=None
    while True:
        ok,f=cap.read()
        if not ok: break
        s=small(f)
        if prev is not None: steps.append(float(np.abs(s-prev).mean()))
        prev=s
        if i in want: out[i]=f
        i+=1
    cap.release(); return i, np.array(steps), out
jobs=[int(x) for x in sys.argv[1:]]
for jid in jobs:
    s,cl,img=db.execute("select settings,clips,image_path from veo_jobs where id=?",(jid,)).fetchone()
    cl=[c for c in json.loads(cl) if c.get('use',True)]
    prev=None
    for c in cl:
        p=f"{ROOT}/{jid}/clips/{c['file']}"
        k=c['qa']['keep_frames']
        n,steps,fr=read(p,set(range(0,49))|{k-1,k-2,100})
        med=float(np.median(steps[:k-1]))
        row={'job':jid,'clip':c['file'][5:7],'model':(c.get('model') or '')[:4],'n':n,'keep':k,'restart':bool(c.get('restart')),'returns':bool(c.get('returns')),'regen':bool(c.get('regen')),'med_step':round(med,3)}
        # head of B
        head=steps[:24]/med
        row['head_steps_x']=[round(float(x),2) for x in head[:12]]
        # startup frames: first index where 3-frame avg >= 0.5*median
        avg=np.convolve(steps/med,np.ones(3)/3,mode='valid')
        row['startup']=int(np.argmax(avg>=0.5))
        row['tail_steps_x']=[round(float(x),2) for x in (steps[k-13:k-1]/med)]
        row['sharp0'],row['sharp12'],row['sharp48'],row['sharp100']=[round(sharp(fr[i])) for i in (0,12,48,100)]
        if c.get('start'):
            st=cv2.imread(c['start'])
            if st is not None:
                st=cv2.resize(st,(fr[0].shape[1],fr[0].shape[0]),interpolation=cv2.INTER_AREA)
                row['start_sharp']=round(sharp(st))
                row['f0_vs_start']=round(float(np.abs(small(fr[0])-small(st)).mean()),2)
                row['dLab_f0_start']=[round(float(x),1) for x in (lab(fr[0])-lab(st))]
                row['dLab_f24_f0']=[round(float(x),1) for x in (lab(fr[24])-lab(fr[0]))]
        if prev is not None:
            pa_last=prev['last']
            row['seam_A_last_to_B1_x']=round(float(np.abs(small(pa_last)-small(fr[1])).mean())/med,2)
            row['seam_A_last_to_B0_x']=round(float(np.abs(small(pa_last)-small(fr[0])).mean())/med,2)
            row['seam_sharp_A_last']=round(sharp(pa_last))
        prev={'last':fr[k-1]}
        print(json.dumps(row,ensure_ascii=False),flush=True)
