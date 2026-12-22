import cv2, numpy as np, sys, os
base="/home/render-3090-tk/code/rendervideo/uploads/veo"
def frames(p):
    cap=cv2.VideoCapture(p); out=[]
    while True:
        ok,f=cap.read()
        if not ok: break
        out.append(cv2.resize(cv2.cvtColor(f,cv2.COLOR_BGR2GRAY),(90,160),interpolation=cv2.INTER_AREA).astype(np.float32))
    return np.array(out)
for job in "41 42 43 44 45".split():
    d=f"{base}/{job}/clips"
    for fn in sorted(os.listdir(d)):
        if fn.endswith(".end.png"):
            c=fn[:-8]; F=frames(f"{d}/{c}.mp4")
            e=cv2.resize(cv2.imread(f"{d}/{fn}",0),(90,160),interpolation=cv2.INTER_AREA).astype(np.float32)
            dd=np.abs(F-e).mean((1,2)); k=int(dd.argmin())
            print(job,c,"N",len(F),"end.png=frame",k,"diff %.2f next %.2f"%(dd[k], np.sort(dd)[1]))
