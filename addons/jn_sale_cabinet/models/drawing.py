import json
import math
import re
import unicodedata
import logging
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import timedelta
from tempfile import TemporaryDirectory
from io import BytesIO
from hashlib import sha256
from itertools import groupby
from pathlib import Path, PurePath
from psycopg2.errors import SerializationFailure
from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command, Domain
from odoo.http import request
from odoo.tools import SQL, OrderedSet, float_is_zero, float_round, format_amount, is_html_empty
from odoo.tools.mail import html_keep_url
from odoo.tools.urls import urljoin
from odoo.addons.payment import utils as payment_utils
from odoo.addons.jn_sale_catalog.models.selection_series import DRAWING_PRODUCT_SERIES
from .cabinet_rules import _cabinet_door_options, _normalize_cabinet_values, _cabinet_accessory_allocations, _CABINET_DOORS


_logger = logging.getLogger(__name__)

_DRAWING_RECOGNITION_WORKER = r'''

import json, os, pathlib, socket, sys, re
payload = json.load(sys.stdin)
os.environ.update(QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1",
                  OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
def no_network(*args, **kwargs):
    raise OSError("Local drawing recognition has no network access")
socket.create_connection = no_network
socket.socket.connect = no_network
client = pathlib.Path(payload["client"])
bundle = pathlib.Path(payload["bundle"])
sys.path.insert(0, str(client))
sys.path.extend([payload["dependencies"], str(bundle), payload["pure_dependencies"]])
handles = [os.add_dll_directory(str(path)) for path in
           (bundle, bundle/"onnxruntime/capi") if path.is_dir()]
os.environ["AI_QUOTE_V3_CORE_ROOT"] = str(client/"v3_core")
os.environ.pop("AIQUOTE_EDOCR2_PYTHON", None)
os.environ.pop("AIQUOTE_EDOCR2_SOURCE", None)
os.environ.pop("AIQUOTE_EDOCR2_MODEL", None)
os.environ.pop("AIQUOTE_MLSD_TINY_MODEL", None)
if payload.get("converter"):
    os.environ["AIQUOTE_ODA_CONVERTER"] = payload["converter"]
import v3_launcher
original_finder = v3_launcher._OriginalPyzFinder
class LocalBundleFinder(original_finder):
    def __init__(self, archive_path):
        super().__init__(archive_path)
        self.bundle_root = bundle
v3_launcher._OriginalPyzFinder = LocalBundleFinder
if "ezdxf" in sys.modules and not hasattr(sys.modules["ezdxf"], "readfile"):
    for name in list(sys.modules):
        if name == "ezdxf" or name.startswith("ezdxf."):
            del sys.modules[name]
core = v3_launcher.load_v3_namespace()
tools = core["DrawingRecognitionTools"]
renderer = pathlib.Path(payload["renderer"])
if renderer.is_file():
    tools._find_pdftoppm = staticmethod(lambda: str(renderer))
from scheme2_ui import _Scheme2PageRecognitionWorker
from recognition_dimensions import dimension_review_hint
from PySide6.QtWidgets import QApplication
app = QApplication.instance() or QApplication([])
import onnxruntime as ort
original_session_init = ort.InferenceSession.__init__
def bounded_session(session, model, sess_options=None, *args, **kwargs):
    options = sess_options if sess_options is not None else ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    original_session_init(session, model, options, *args, **kwargs)
ort.InferenceSession.__init__ = bounded_session
source = pathlib.Path(payload["path"])
page_sources = [(source, 0)]
if source.suffix.lower() == ".pdf":
    from pypdf import PdfReader
    with PdfReader(str(source)) as reader:
        page_sources = [(source, index) for index in range(len(reader.pages))]
elif source.suffix.lower() in (".tif", ".tiff"):
    from PIL import Image
    with Image.open(source) as image:
        page_sources = []
        for index in range(image.n_frames):
            image.seek(index)
            target = source.parent / ("frame-%s.png" % (index+1))
            image.convert("RGB").save(target)
            page_sources.append((target, 0))
pages, candidates, errors = [], [], []
for index, (page_source, source_index) in enumerate(page_sources):
    if index != payload.get("page_index", 0):
        continue
    entry = {"source_path":str(page_source), "page_index":source_index,
             "page_count":len(page_sources), "key":"page-%s" % (index+1)}
    results, failures = [], []
    task = _Scheme2PageRecognitionWorker(tools, entry)
    task.succeeded.connect(lambda _key, value: results.append(value))
    task.failed.connect(lambda _key, message: failures.append(message))
    task.run()
    if failures or not results:
        errors.append({"page":index+1, "message":failures[0] if failures else "未返回识别结果"})
        continue
    result = results[0]
    result["source_page_number"] = index+1
    pages.append(result)
    records = result.get("cabinet_candidates") or core["build_review_candidates"](result) or [result]
    for record in records:
        if not isinstance(record, dict):
            continue
        record["source_page_number"] = index+1
        record["manual_reviewed"] = False
        record["manual_confirmation_checked"] = False
        features = record.get("recognized_features") or {}
        facts = features.get("facts") or {}
        suggested = {}
        dimensions = record.get("dimensions") or []
        recognition = record.get("dimension_recognition") or {}
        if dimensions and recognition.get("status") == "recognized":
            width, height, depth = dimensions[0]
            suggested.update(width_mm=width, height_mm=height, depth_mm=depth)
        # Preserve a detected ganged width instead of flattening it to one total.
        specification = str(record.get("specification") or "")
        split = re.match(r"^\s*[（(]\s*(\d+(?:\.\d+)?(?:\s*\+\s*\d+(?:\.\d+)?)+)\s*[)）]\s*[×xX*/]", specification)
        if split:
            parts = [float(part.strip()) for part in split.group(1).split("+")]
            if 2 <= len(parts) <= 20 and all(part > 0 for part in parts):
                suggested.update(width_expression="+".join(f"{part:g}" for part in parts), width_mm=sum(parts))
        for target, fact_name in (("material","material"), ("thickness_mm","body_thickness_mm")):
            fact = facts.get(fact_name) or {}
            if fact.get("value") is not None and fact.get("origin") == "drawing":
                if target != "material" or fact["value"] in ("SUS304", "SUS316", "SECC", "SGCC"):
                    suggested[target] = fact["value"]
        door = (facts.get("door_layout") or {}).get("value")
        if door:
            suggested["door_type"] = {"front_single":"前单开门", "front_double":"前双开门"}.get(door, str(door))
        code = record.get("product_code")
        if code:
            suggested["product_code"] = str(code)
        text = str(record.get("raw_text") or record.get("text") or "")
        attachments = list(core["MainWindow"].recommend_attachment_names(text) or [])
        notes = []
        if record.get("specification"):
            notes.append("规格候选：" + str(record["specification"]))
        material = facts.get("material") or {}
        if material.get("value"):
            notes.append("材质依据：" + str(material.get("evidence") or material["value"]))
        if record.get("height_terms_mm"):
            notes.append("高度含箱体与底座分项，请按原图核对：" + str(record["height_terms_mm"]))
        if recognition.get("status") != "recognized":
            notes.append(dimension_review_hint(record))
        if attachments:
            notes.append("附件建议（数量待核对）："+"、".join(attachments))
        warnings = record.get("specification_warnings") or []
        notes.extend(str(warning) for warning in warnings)
        summary = "\n".join(dict.fromkeys(note for note in notes if note))
        candidates.append({"name":record.get("name") or result.get("name") or "待复核项目",
                           "page":index+1, "suggested":suggested,
                           "summary":summary or "请对照原图核对选型参数。",
                           "attachment_names":attachments, "raw":record})
from hashlib import sha256
output = {"schema_version":1, "page_count":len(page_sources), "pages":pages,
          "candidates":candidates, "errors":errors,
          "core_manifest_sha256":sha256((client/"v3_core/manifest.json").read_bytes()).hexdigest()}
print("ODOO_RECOGNITION_RESULT="+json.dumps(output,ensure_ascii=False,default=str),flush=True)


'''

_DRAWING_DIMENSION_WORKER = _DRAWING_RECOGNITION_WORKER.split("source = pathlib.Path")[0] + r'''


import re, subprocess, typing
import cv2
import numpy as np
import PIL._typing
# The shipped OCR renderer imports Pillow type aliases newer than Odoo's Pillow.
# These aliases are only annotations; image decoding below stays inside OpenCV.
if not hasattr(PIL._typing, "Coords"):
    PIL._typing.Coords = typing.Sequence[float]
if not hasattr(PIL._typing, "StrOrBytesPath"):
    PIL._typing.StrOrBytesPath = typing.Union[str, bytes, os.PathLike]
source = pathlib.Path(payload["path"])
page_number = payload["page"]
rotation = payload["rotation"]
orientation=payload.get("orientation",0)
display_rotation=rotation
rotation=(rotation-orientation)%360
click_point = list(payload["point"])
u,v = click_point
if rotation == 90: payload["point"] = [v,1-u]
elif rotation == 180: payload["point"] = [1-u,1-v]
elif rotation == 270: payload["point"] = [1-v,u]
manual_rect=payload.get("rect")
if manual_rect:
    a,b,c,d=manual_rect
    if rotation==90:manual_rect=[b,1-a-c,d,c]
    elif rotation==180:manual_rect=[1-a-c,1-b-d,c,d]
    elif rotation==270:manual_rect=[1-b-d,a,d,c]
pdf_page = None
if source.suffix.lower() == ".pdf":
    from pypdf import PdfReader
    reader = PdfReader(str(source))
    pdf_page = reader.pages[page_number-1]
    image_path = source.parent / "dimension-page"
    rendered = subprocess.run([payload["renderer"], "-f", str(page_number), "-l", str(page_number),
        "-singlefile", "-cropbox", "-scale-to", "2400", "-png", str(source), str(image_path)],
        capture_output=True, timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if rendered.returncode:
        raise ValueError("无法渲染当前 PDF 页")
    content = image_path.with_suffix(".png").read_bytes()
else:
    content = source.read_bytes()
image = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR)
if image is None:
    raise ValueError("无法读取当前图纸")
if orientation:
    image=cv2.rotate(image,{90:cv2.ROTATE_90_CLOCKWISE,180:cv2.ROTATE_180,270:cv2.ROTATE_90_COUNTERCLOCKWISE}[orientation])
height, width = image.shape[:2]
if max(width, height) > 2400:
    ratio = 2400 / max(width, height)
    image = cv2.resize(image, (round(width*ratio), round(height*ratio)))
height, width = image.shape[:2]
px, py = payload["point"][0]*width, payload["point"][1]*height
gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)[1]
ink = cv2.bitwise_or(ink,cv2.adaptiveThreshold(gray,255,cv2.ADAPTIVE_THRESH_GAUSSIAN_C,cv2.THRESH_BINARY_INV,31,9))
closed = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((3,3),np.uint8))
contours, hierarchy = cv2.findContours(closed, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
rectangles = []
cores = []
for contour in contours:
    x,y,w,h = cv2.boundingRect(contour)
    if w < max(20,width*.025) or h < max(25,height*.035) or w*h > width*height*.55:
        continue
    if x <= 2 and x+w >= width-2 or y <= 2 and y+h >= height-2:
        continue
    approximation=cv2.approxPolyDP(contour,cv2.arcLength(contour,True)*.01,True)
    if cv2.contourArea(contour)/(w*h) < .90 or len(approximation)>8 or not cv2.isContourConvex(approximation):
        continue
    if any(abs(x-a[0])+abs(y-a[1])+abs(w-a[2])+abs(h-a[3]) < 15 for a in cores):
        continue
    cores.append((x,y,w,h))
    if not (x-3 <= px <= x+w+3 and y-3 <= py <= y+h+3):
        continue
    rectangles.append((x,y,w,h))
if manual_rect:
    mx,my,mw,mh=manual_rect
    left=max(0,round(mx*width));top=max(0,round(my*height))
    right=min(width,round((mx+mw)*width));bottom=min(height,round((my+mh)*height))
    # Contours help associate labels with cabinet edges, but never change the
    # user-drawn selection or read labels outside it.
    cores=[r for r in cores if r[0]>=left and r[1]>=top and r[0]+r[2]<=right and r[1]+r[3]<=bottom]
    rectangles=[r for r in rectangles if r[0]>=left and r[1]>=top and r[0]+r[2]<=right and r[1]+r[3]<=bottom]
    if not rectangles:
        # Recover an open contour from four connected straight cabinet edges.
        vm=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((max(20,round(height*.035)),1),np.uint8))
        hm=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,max(20,round(width*.025))),np.uint8))
        vertical=[];horizontal=[]
        for c in cv2.findContours(vm,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
            a,b,cw,ch=cv2.boundingRect(c)
            if b-3<=py<=b+ch+3:vertical.append((a+cw/2,b,b+ch))
        for c in cv2.findContours(hm,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
            a,b,cw,ch=cv2.boundingRect(c);horizontal.append((b+ch/2,a,a+cw))
        le=sorted([v for v in vertical if v[0]<=px],key=lambda v:px-v[0])[:12]
        ri=sorted([v for v in vertical if v[0]>=px],key=lambda v:v[0]-px)[:12]
        for l in le:
            for r in ri:
                a,b=l[0],max(l[1],r[1]);cw,ch=r[0]-a,min(l[2],r[2])-b
                if cw<max(20,width*.025) or ch<max(25,height*.035) or cw*ch>width*height*.55:continue
                tolerance=max(5,ch*.02)
                tops=[p for p,u,v in horizontal if b-tolerance<=p<=py and u<=a+5 and v>=a+cw-5]
                bottoms=[p for p,u,v in horizontal if py<=p<=b+ch+tolerance and u<=a+5 and v>=a+cw-5]
                if tops and bottoms:
                    y0,y1=max(tops),min(bottoms)
                    if y1-y0>=max(25,height*.035):rectangles.append(tuple(round(v) for v in (a,y0,cw,y1-y0)))
        if rectangles:rectangles=[min(rectangles,key=lambda r:r[2]*r[3])]
    rectangles=[r for r in rectangles if r[0]>=left and r[1]>=top and r[0]+r[2]<=right and r[1]+r[3]<=bottom]
    if cores or rectangles:
        x,y,w,h=max(rectangles or cores,key=lambda r:r[2]*r[3])
        for _ in range(8):
            before=(x,y,w,h)
            for a,b,c,d in cores:
                if abs(b-y)<max(5,h*.035) and abs(b+d-y-h)<max(5,h*.035) and a<=x+w+max(6,w*.06) and a+c>=x-max(6,w*.06):
                    nx,ny=min(x,a),min(y,b)
                    w,h=max(x+w,a+c)-nx,max(y+h,b+d)-ny;x,y=nx,ny
            if before==(x,y,w,h):break
        # A handle cut-out can open one door's contour. Match the continuous paired
        # cabinet edges beside the clicked interior to include both doors in that case.
        for horizontal in (True,):
            span=w if horizontal else h
            mask=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,max(15,round(span*.6))) if horizontal else (max(15,round(span*.6)),1),np.uint8))
            edges=[]
            for c in cv2.findContours(mask,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
                a,b,cw,ch=cv2.boundingRect(c)
                pos,start,end=(b+ch/2,a,a+cw) if horizontal else (a+cw/2,b,b+ch)
                origin=x if horizontal else y
                if start<=origin+span*.1 and end>=origin+span*.9:edges.append((pos,start,end))
            low,high=(y,y+h) if horizontal else (x,x+w)
            tolerance=max(5,(h if horizontal else w)*.035)
            first=sorted([e for e in edges if abs(e[0]-low)<=tolerance],key=lambda e:abs(e[0]-low))
            last=sorted([e for e in edges if abs(e[0]-high)<=tolerance],key=lambda e:abs(e[0]-high))
            if first and last:
                begin=max(first[0][1],last[0][1]);end=min(first[0][2],last[0][2])
                if span<=end-begin<=span*4:
                    if horizontal:x,w=round(begin),round(end-begin)
                    else:y,h=round(begin),round(end-begin)
        # Snap the joined interiors to nearby cabinet edges, excluding the more distant
        # dimension-line rectangle which used to enlarge the entire selected view.
        def nearby_edges(horizontal):
            length=max(15,round((w if horizontal else h)*.65))
            mask=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,length) if horizontal else (length,1),np.uint8))
            found=[]
            for c in cv2.findContours(mask,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
                a,b,cw,ch=cv2.boundingRect(c)
                if horizontal and cw>=w*.65 and a<=x+w*.15 and a+cw>=x+w*.85:found.append(b+ch/2)
                elif not horizontal and ch>=h*.65 and b<=y+h*.15 and b+ch>=y+h*.85:found.append(a+cw/2)
            return found
        horizontal_edges,vertical_edges=nearby_edges(True),nearby_edges(False)
        oldx,oldy,oldright,oldbottom=x,y,x+w,y+h
        frame_band=max(8,min(w,h)*.07)
        xs=[v for v in vertical_edges if oldx-frame_band<=v<=oldx+2]
        xe=[v for v in vertical_edges if oldright-2<=v<=oldright+frame_band]
        ys=[v for v in horizontal_edges if oldy-frame_band<=v<=oldy+2]
        ye=[v for v in horizontal_edges if oldbottom-2<=v<=oldbottom+frame_band]
        x=round(min(xs,default=oldx));y=round(min(ys,default=oldy))
        w=round(max(xe,default=oldright))-x;h=round(max(ye,default=oldbottom))-y
        x=max(left,x);y=max(top,y)
        w=min(right-x,w);h=min(bottom-y,h)
        body=(x,y,w,h)
    else:
        body=(left,top,right-left,bottom-top)
    x,y,w,h=body
else:
    if not rectangles:
        # Recover an open contour from four connected straight cabinet edges.
        vm=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((max(20,round(height*.035)),1),np.uint8))
        hm=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,max(20,round(width*.025))),np.uint8))
        vertical=[];horizontal=[]
        for c in cv2.findContours(vm,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
            a,b,cw,ch=cv2.boundingRect(c)
            if b-3<=py<=b+ch+3:vertical.append((a+cw/2,b,b+ch))
        for c in cv2.findContours(hm,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
            a,b,cw,ch=cv2.boundingRect(c);horizontal.append((b+ch/2,a,a+cw))
        le=sorted([v for v in vertical if v[0]<=px],key=lambda v:px-v[0])[:12]
        ri=sorted([v for v in vertical if v[0]>=px],key=lambda v:v[0]-px)[:12]
        for l in le:
            for r in ri:
                a,b=l[0],max(l[1],r[1]);cw,ch=r[0]-a,min(l[2],r[2])-b
                if cw<max(20,width*.025) or ch<max(25,height*.035) or cw*ch>width*height*.55:continue
                tolerance=max(5,ch*.02)
                tops=[p for p,u,v in horizontal if b-tolerance<=p<=py and u<=a+5 and v>=a+cw-5]
                bottoms=[p for p,u,v in horizontal if py<=p<=b+ch+tolerance and u<=a+5 and v>=a+cw-5]
                if tops and bottoms:
                    y0,y1=max(tops),min(bottoms)
                    if y1-y0>=max(25,height*.035):rectangles.append(tuple(round(v) for v in (a,y0,cw,y1-y0)))
        if rectangles:rectangles=[min(rectangles,key=lambda r:r[2]*r[3])]
    if not rectangles:
        # Seed from a nearby closed door when a handle/leader opens the clicked door.
        # The final cabinet bounds below must still contain the actual click.
        nearby=[]
        for a,b,c,d in cores:
            dx=max(a-px,0,px-a-c);dy=max(b-py,0,py-b-d)
            if dx<=c and dy<=max(5,height*.01) or dy<=d and dx<=max(5,width*.01):
                nearby.append((dx*dx+dy*dy,(a,b,c,d)))
        if nearby:rectangles=[min(nearby,key=lambda item:item[0])[1]]
    if not rectangles:
        print("ODOO_DIMENSION_RESULT="+json.dumps({"error":"此处未找到明确的视图轮廓，请点击柜体内部；也可手工填写尺寸。"},ensure_ascii=False))
        sys.exit(0)
    smallest = min(r[2]*r[3] for r in rectangles)
    rectangles = sorted([r for r in rectangles if r[2]*r[3] <= smallest*4],key=lambda r:r[2]*r[3],reverse=True)[:4]
    x,y,w,h = rectangles[0]
    # Join adjacent door interiors belonging to the same view, never distant views.
    for _ in range(8):
        before=(x,y,w,h)
        for a,b,c,d in cores:
            aligned=abs(b-y)<max(5,h*.035) and abs(b+d-y-h)<max(5,h*.035)
            adjacent=a<=x+w+max(6,w*.06) and a+c>=x-max(6,w*.06)
            if aligned and adjacent:
                nx,ny=min(x,a),min(y,b)
                w,h=max(x+w,a+c)-nx,max(y+h,b+d)-ny
                x,y=nx,ny
        if before==(x,y,w,h):break
    # A handle cut-out can open one door's contour. Match the continuous paired
    # cabinet edges beside the clicked interior to include both doors in that case.
    for horizontal in (True,):
        span=w if horizontal else h
        mask=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,max(15,round(span*.6))) if horizontal else (max(15,round(span*.6)),1),np.uint8))
        edges=[]
        for c in cv2.findContours(mask,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
            a,b,cw,ch=cv2.boundingRect(c)
            pos,start,end=(b+ch/2,a,a+cw) if horizontal else (a+cw/2,b,b+ch)
            origin=x if horizontal else y
            if start<=origin+span*.1 and end>=origin+span*.9:edges.append((pos,start,end))
        low,high=(y,y+h) if horizontal else (x,x+w)
        tolerance=max(5,(h if horizontal else w)*.035)
        first=sorted([e for e in edges if abs(e[0]-low)<=tolerance],key=lambda e:abs(e[0]-low))
        last=sorted([e for e in edges if abs(e[0]-high)<=tolerance],key=lambda e:abs(e[0]-high))
        if first and last:
            begin=max(first[0][1],last[0][1]);end=min(first[0][2],last[0][2])
            if span<=end-begin<=span*4:
                if horizontal:x,w=round(begin),round(end-begin)
                else:y,h=round(begin),round(end-begin)
    # Snap the joined interiors to nearby cabinet edges, excluding the more distant
    # dimension-line rectangle which used to enlarge the entire selected view.
    def nearby_edges(horizontal):
        length=max(15,round((w if horizontal else h)*.65))
        mask=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,length) if horizontal else (length,1),np.uint8))
        found=[]
        for c in cv2.findContours(mask,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
            a,b,cw,ch=cv2.boundingRect(c)
            if horizontal and cw>=w*.65 and a<=x+w*.15 and a+cw>=x+w*.85:found.append(b+ch/2)
            elif not horizontal and ch>=h*.65 and b<=y+h*.15 and b+ch>=y+h*.85:found.append(a+cw/2)
        return found
    horizontal_edges,vertical_edges=nearby_edges(True),nearby_edges(False)
    oldx,oldy,oldright,oldbottom=x,y,x+w,y+h
    frame_band=max(8,min(w,h)*.07)
    xs=[v for v in vertical_edges if oldx-frame_band<=v<=oldx+2]
    xe=[v for v in vertical_edges if oldright-2<=v<=oldright+frame_band]
    ys=[v for v in horizontal_edges if oldy-frame_band<=v<=oldy+2]
    ye=[v for v in horizontal_edges if oldbottom-2<=v<=oldbottom+frame_band]
    x=round(min(xs,default=oldx));y=round(min(ys,default=oldy))
    w=round(max(xe,default=oldright))-x;h=round(max(ye,default=oldbottom))-y
    body=(x,y,w,h)
    if not (x-3<=px<=x+w+3 and y-3<=py<=y+h+3):
        print("ODOO_DIMENSION_RESULT="+json.dumps({"error":"此处未找到明确的视图轮廓，请点击柜体内部；也可手工填写尺寸。"},ensure_ascii=False))
        sys.exit(0)

def distance_to_rect(cx,cy,r):
    a,b,c,d=r
    return max(a-cx,0,cx-a-c)**2+max(b-cy,0,cy-b-d)**2
neighbours=[r for r in cores if r[0]+r[2]<x-5 or r[0]>x+w+5 or r[1]+r[3]<y-5 or r[1]>y+h+5]
# The surrounding band includes dimension text, not the drawing's title block.
if not manual_rect:
    left=max(0,round(x-w*.65)); right=min(width,round(x+w*1.65))
    top=max(0,round(y-h*.25)); bottom=min(height,round(y+h*1.28))
tokens=[]
def token(text, points, confidence, origin):
    clean=re.sub(r"\s+", "",str(text)).replace("，", ".").strip()
    match=re.fullmatch(r"(?:(总宽|宽度|宽|总深|深度|深|总高|高度|高|[WDHwdh])[:：=]?)?(\d+(?:\.\d{1,3})?)(?:[mM]{2}|毫米)?",clean)
    if not match:
        return
    value=float(match.group(2))
    if not 0 < value <= 100000 or confidence < .75:
        return
    points=np.asarray(points,dtype=float)
    a,b=points.min(axis=0);c,d=points.max(axis=0)
    cx,cy=(a+c)/2,(b+d)/2
    if not(left<=cx<=right and top<=cy<=bottom) or (manual_rect and not (a>=left and b>=top and c<=right and d<=bottom)):
        return
    own_distance=distance_to_rect(cx,cy,body)
    if not manual_rect and own_distance and any(distance_to_rect(cx,cy,r)<own_distance*.45 for r in neighbours):
        return
    prefix=match.group(1) or ""
    axis="vertical" if prefix in ("总高","高度","高","H","h") else "horizontal" if prefix else ""
    if axis=="" and (cx < x+w*.12 or cx > x+w*.88) and y <= cy <= y+h:
        axis="vertical"
    if axis=="" and x-w*.15<=cx<=x+w*1.15 and (cy<y+h*.12 or cy>y+h*.88):
        axis="horizontal"
    if not axis:
        return
    if any(item["value"]==value and item["axis"]==axis and abs(item["cx"]-cx)<15 and abs(item["cy"]-cy)<15 for item in tokens):
        return
    tokens.append({"text":str(text).strip(),"value":value,"axis":axis,"cx":cx,"cy":cy,
        "rect":[float(a/width),float(b/height),float((c-a)/width),float((d-b)/height)],
        "confidence":round(float(confidence),3),"origin":origin,"explicit":bool(prefix)})

if pdf_page is not None:
    box=pdf_page.cropbox; cw,ch=float(box.width),float(box.height)
    turn=(int(pdf_page.get("/Rotate",0))+orientation)%360
    def pdf_point(a,b):
        u,v=(a-float(box.left))/cw,1-(b-float(box.bottom))/ch
        if turn==90:u,v=1-v,u
        elif turn==180:u,v=1-u,1-v
        elif turn==270:u,v=v,1-u
        return u*width,v*height
    def visitor(text, cm, tm, font, size):
        for match in re.finditer(r"\S+",text):
            part=match.group(0); offset=match.start()*size*.52; length=len(part)*size*.52
            def transform(a,b):
                q=a*tm[0]+b*tm[2]+tm[4];r=a*tm[1]+b*tm[3]+tm[5]
                return pdf_point(q*cm[0]+r*cm[2]+cm[4],q*cm[1]+r*cm[3]+cm[5])
            token(part,[transform(offset,-size*.2),transform(offset+length,-size*.2),
                        transform(offset+length,size*.85),transform(offset,size*.85)],1,"pdf_text")
    try: pdf_page.extract_text(visitor_text=visitor)
    except Exception: pass

# Raster/scanned drawings need local character reading only; no cabinet AI or remote service.
if not all(any(t["axis"]==axis for t in tokens) for axis in ("horizontal","vertical")):
    engine,problem=core["_rapidocr_reading_contract"]["_load_rapidocr_engine"]()
    if engine is not None:
        roi=image[top:bottom,left:right]
        for angle in (0,90):
            if angle and any(t["axis"]=="vertical" for t in tokens):break
            raster=roi if not angle else cv2.rotate(roi,cv2.ROTATE_90_CLOCKWISE)
            out=engine(raster,use_cls=True)
            if out.boxes is None:continue
            for coords,text,confidence in zip(out.boxes,out.txts,out.scores):
                pts=np.array(coords,dtype=float)
                if angle:
                    pts=np.column_stack([pts[:,1],roi.shape[0]-pts[:,0]])
                pts+=np.array([left,top]);token(text,pts,confidence,"local_ocr")

def line_groups(horizontal):
    length=max(8,round((w if horizontal else h)*.05))
    mask=cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((1,length) if horizontal else (length,1),np.uint8))
    raw=[]
    for c in cv2.findContours(mask,cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]:
        a,b,cw,ch=cv2.boundingRect(c)
        if horizontal and cw>=length:raw.append((b+ch/2,a,a+cw))
        elif not horizontal and ch>=length:raw.append((a+cw/2,b,b+ch))
    groups=[]
    for pos,start,end in sorted(raw):
        def can_join(group):
            if abs(group[0]-pos)>=4:return False
            gap=max(0,start-group[2],group[1]-end)
            span=w if horizontal else h
            if gap<=max(5,span*.08):return True
            if gap>span*.3:return False
            lo,hi=(group[2],start) if start>group[2] else (end,group[1])
            return any(t["axis"]==("horizontal" if horizontal else "vertical")
                and abs((t["cy"] if horizontal else t["cx"])-pos)<max(12,(t["rect"][3]*height if horizontal else t["rect"][2]*width)*1.5)
                and lo-5<=(t["cx"] if horizontal else t["cy"])<=hi+5 for t in tokens)
        found=next((g for g in groups if can_join(g)),None)
        if found:found[1]=min(found[1],start);found[2]=max(found[2],end)
        else:groups.append([pos,start,end])
    return groups
hlines,vlines=line_groups(True),line_groups(False)
def crosses(groups, coordinate, start, end, tolerance):
    return any(abs(p-coordinate)<=tolerance and a<=min(start,end)+tolerance and b>=max(start,end)-tolerance for p,a,b in groups)
for item in tokens:
    horizontal=item["axis"]=="horizontal";cx,cy=item["cx"],item["cy"]
    lines=hlines if horizontal else vlines
    spans=[]
    for pos,start,end in lines:
        if horizontal:
            if not (y-h*.3<=pos<=y+h*1.3) or y+5<pos<y+h-5:continue
            if abs(pos-cy)>max(35,h*.1):continue
            if not start-w*.05<=cx<=end+w*.05:continue
            error=(abs(start-x)+abs(end-x-w))/w
            edge=y if pos<y+h/2 else y+h
            linked=error<.2 and crosses(vlines,start,edge,pos,max(8,w*.04)) and crosses(vlines,end,edge,pos,max(8,w*.04))
        else:
            if not (x-w*.5<=pos<=x+w*1.5) or x+5<pos<x+w-5:continue
            if abs(pos-cx)>max(35,w*.2):continue
            if not start-h*.05<=cy<=end+h*.05:continue
            error=(abs(start-y)+abs(end-y-h))/h
            edge=x if pos<x+w/2 else x+w
            linked=error<.2 and crosses(hlines,start,edge,pos,max(8,h*.04)) and crosses(hlines,end,edge,pos,max(8,h*.04))
        distance=abs(pos-(cy if horizontal else cx))
        spans.append((distance,error,linked))
    nearest=min(spans,key=lambda pair:pair[0]) if spans else None
    item["linked"]=bool(nearest and nearest[2])
    item["score"]=round((8 if item["explicit"] else 0)+(6 if item["linked"] else 0)+(5-12*nearest[1] if nearest else 0),3)
    item["explicit_label"]=item["explicit"]
    item.pop("cx");item.pop("cy");item.pop("explicit")
for axis in ("horizontal","vertical"):
    if any(t["axis"]==axis and t["linked"] for t in tokens):
        tokens=[t for t in tokens if t["axis"]!=axis or t["linked"] or t["explicit_label"]]
tokens=sorted(tokens,key=lambda t:(t["axis"],-t["score"],-t["confidence"]))[:50]
for index,item in enumerate(tokens):item["id"]=str(index+1)
def best(axis):
    group=[t for t in tokens if t["axis"]==axis]
    if not group:return None
    head=group[0];others=[t for t in group if t["value"]!=head["value"]]
    if not head["linked"] and not head["explicit_label"]:return None
    if others and head["score"]-others[0]["score"]<.7:return None
    return head["id"]
def display_rect(r):
    x,y,w,h=r
    if rotation==90:x,y,w,h=1-y-h,x,h,w
    elif rotation==180:x,y=1-x-w,1-y-h
    elif rotation==270:x,y,w,h=y,1-x-w,h,w
    return [round(v,6) for v in (x,y,w,h)]
def norm(r):return display_rect([r[0]/width,r[1]/height,r[2]/width,r[3]/height])
for item in tokens:item["rect"]=display_rect(item["rect"])
body_rect=norm(body)
rx,ry,rw,rh=body_rect
extent=[rx,ry,rx+rw,ry+rh]
for item in tokens:
    a,b,c,d=item["rect"]
    extent=[min(extent[0],a),min(extent[1],b),max(extent[2],a+c),max(extent[3],b+d)]
regions=[[max(0,extent[0]-.004),max(0,extent[1]-.004),min(1,extent[2]+.004)-max(0,extent[0]-.004),min(1,extent[3]+.004)-max(0,extent[1]-.004)],body_rect]
if manual_rect:regions=[display_rect(manual_rect)]
output={"selection_mode":"manual" if manual_rect else "auto","reader_version":3,"page":page_number,"rotation":display_rotation,"orientation":orientation,"regions":regions,"body":body_rect,
    "tokens":tokens,"horizontal":best("horizontal"),"vertical":best("vertical"),"point":click_point}
print("ODOO_DIMENSION_RESULT="+json.dumps(output,ensure_ascii=False),flush=True)



'''

_DRAWING_ORIENTATION_WORKER = r'''
import json,sys
payload=json.load(sys.stdin)


import json, os, pathlib, socket, sys

os.environ.update(QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1",
                  OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
def no_network(*args, **kwargs):
    raise OSError("Local drawing recognition has no network access")
socket.create_connection = no_network
socket.socket.connect = no_network
client = pathlib.Path(payload["client"])
bundle = pathlib.Path(payload["bundle"])
sys.path.insert(0, str(client))
sys.path.extend([payload["dependencies"], str(bundle), payload["pure_dependencies"]])
handles = [os.add_dll_directory(str(path)) for path in
           (bundle, bundle/"onnxruntime/capi") if path.is_dir()]
os.environ["AI_QUOTE_V3_CORE_ROOT"] = str(client/"v3_core")
os.environ.pop("AIQUOTE_EDOCR2_PYTHON", None)
os.environ.pop("AIQUOTE_EDOCR2_SOURCE", None)
os.environ.pop("AIQUOTE_EDOCR2_MODEL", None)
os.environ.pop("AIQUOTE_MLSD_TINY_MODEL", None)
if payload.get("converter"):
    os.environ["AIQUOTE_ODA_CONVERTER"] = payload["converter"]

from drawing_orientation import pdf_view_rotation,raster_view_rotation
source=pathlib.Path(payload["path"])
angle=None;method="local_text"
if source.suffix.lower()==".pdf":
    from pypdf import PdfReader
    with PdfReader(str(source)) as reader:
        angle=pdf_view_rotation(reader.pages[payload["page"]-1])
    if angle is not None:method="pdf_visible_text"
if angle is None:
    # Only scanned/ambiguous pages load the OCR runtime. Most vector PDFs
    # finish using visible text in a fraction of the former cold-start time.
    exec('\n\nimport json, os, pathlib, socket, sys\n\nos.environ.update(QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1",\n                  OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")\ndef no_network(*args, **kwargs):\n    raise OSError("Local drawing recognition has no network access")\nsocket.create_connection = no_network\nsocket.socket.connect = no_network\nclient = pathlib.Path(payload["client"])\nbundle = pathlib.Path(payload["bundle"])\nsys.path.insert(0, str(client))\nsys.path.extend([payload["dependencies"], str(bundle), payload["pure_dependencies"]])\nhandles = [os.add_dll_directory(str(path)) for path in\n           (bundle, bundle/"onnxruntime/capi") if path.is_dir()]\nos.environ["AI_QUOTE_V3_CORE_ROOT"] = str(client/"v3_core")\nos.environ.pop("AIQUOTE_EDOCR2_PYTHON", None)\nos.environ.pop("AIQUOTE_EDOCR2_SOURCE", None)\nos.environ.pop("AIQUOTE_EDOCR2_MODEL", None)\nos.environ.pop("AIQUOTE_MLSD_TINY_MODEL", None)\nif payload.get("converter"):\n    os.environ["AIQUOTE_ODA_CONVERTER"] = payload["converter"]\nimport v3_launcher\noriginal_finder = v3_launcher._OriginalPyzFinder\nclass LocalBundleFinder(original_finder):\n    def __init__(self, archive_path):\n        super().__init__(archive_path)\n        self.bundle_root = bundle\nv3_launcher._OriginalPyzFinder = LocalBundleFinder\nif "ezdxf" in sys.modules and not hasattr(sys.modules["ezdxf"], "readfile"):\n    for name in list(sys.modules):\n        if name == "ezdxf" or name.startswith("ezdxf."):\n            del sys.modules[name]\ncore = v3_launcher.load_v3_namespace()\ntools = core["DrawingRecognitionTools"]\nrenderer = pathlib.Path(payload["renderer"])\nif renderer.is_file():\n    tools._find_pdftoppm = staticmethod(lambda: str(renderer))\nfrom scheme2_ui import _Scheme2PageRecognitionWorker\nfrom recognition_dimensions import dimension_review_hint\nfrom PySide6.QtWidgets import QApplication\napp = QApplication.instance() or QApplication([])\nimport onnxruntime as ort\noriginal_session_init = ort.InferenceSession.__init__\ndef bounded_session(session, model, sess_options=None, *args, **kwargs):\n    options = sess_options if sess_options is not None else ort.SessionOptions()\n    options.intra_op_num_threads = 2\n    options.inter_op_num_threads = 1\n    options.add_session_config_entry("session.intra_op.allow_spinning", "0")\n    options.add_session_config_entry("session.inter_op.allow_spinning", "0")\n    original_session_init(session, model, options, *args, **kwargs)\nort.InferenceSession.__init__ = bounded_session\n')
    import cv2,numpy as np,subprocess,typing
    import PIL._typing
    from PySide6.QtGui import QImage
    if not hasattr(PIL._typing,"Coords"):PIL._typing.Coords=typing.Sequence[float]
    if not hasattr(PIL._typing,"StrOrBytesPath"):PIL._typing.StrOrBytesPath=typing.Union[str,bytes,os.PathLike]
    if source.suffix.lower()==".pdf":
        target=source.parent/"orientation-page"
        result=subprocess.run([payload["renderer"],"-f",str(payload["page"]),"-l",str(payload["page"]),
            "-singlefile","-cropbox","-scale-to","1800","-png",str(source),str(target)],
            capture_output=True,timeout=25,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if result.returncode:raise ValueError("当前页面无法渲染")
        content=target.with_suffix(".png").read_bytes()
    else:content=source.read_bytes()
    pixels=cv2.imdecode(np.frombuffer(content,np.uint8),cv2.IMREAD_COLOR)
    encoded=cv2.imencode(".png",pixels)[1].tobytes() if pixels is not None else b""
    image=QImage.fromData(encoded)
    if not image.isNull():
        engine,problem=core["_rapidocr_reading_contract"]["_load_rapidocr_engine"]()
        if engine is not None:
            def read_text(data):
                pixels=cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR)
                return engine(pixels,use_cls=False) if pixels is not None else None
            angle=raster_view_rotation(image,read_text,lambda:False)
print("ODOO_ORIENTATION_RESULT="+json.dumps({"angle":angle,"confirmed":angle is not None,"method":method}),flush=True)

'''

class SaleOrderDrawing(models.Model):
    _name = "sale.order.drawing"
    _description = "报价单图纸与选型"
    _order = "id desc"
    _check_company_auto = True

    order_id = fields.Many2one("sale.order", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="order_id.company_id", store=True, index=True)
    name = fields.Char(string="图纸文件", required=True)
    file_data = fields.Binary(string="图纸内容", required=True, attachment=True, copy=False)
    upload_files = fields.Json(string="待上传图纸", store=False, copy=False)
    file_kind = fields.Selection(
        [("pdf", "PDF"), ("image", "图片"), ("cad", "CAD")],
        compute="_compute_file_kind",
    )
    page_count = fields.Integer(string="图纸页数", readonly=True)
    page_label = fields.Char(string="页数", compute="_compute_page_label")
    state = fields.Selection(
        [("pending", "待选型"), ("confirmed", "已选型")],
        string="选型状态", default="pending", required=True, readonly=True, copy=False,
    )
    product_series = fields.Selection(DRAWING_PRODUCT_SERIES, string="产品类型")
    product_template_id = fields.Many2one(
        "product.template", string="产品主档", check_company=True,
        domain=lambda self: self.env["sale.order.line"]._domain_product_id(),
    )
    quantity = fields.Float(string="数量", default=1, digits="Product Unit")
    uom_id = fields.Many2one(related="product_template_id.uom_id", string="单位")
    width_mm = fields.Float(string="宽度（mm）", digits=(12, 2))
    width_expression = fields.Char(string="宽度（mm）", help="填写单宽或按柜位顺序用半角 + 分隔，例如 600+600。")
    cabinet_configuration = fields.Json(string="门型与柜位", copy=False)
    depth_mm = fields.Float(string="深度（mm）", digits=(12, 2))
    height_mm = fields.Float(string="高度（mm）", digits=(12, 2))
    material = fields.Char(string="材质", default="SECC")
    thickness_mm = fields.Float(
        string="箱体料厚（mm）", default=1.5, digits=(12, 3),
        help="箱体输入料厚；门板、安装板等板件按各自目录规则处理，不共用此料厚。")
    coating_type = fields.Selection(
        [("none","无"),("gloss","平光"),("orange","橘纹")],
        string="喷塑", default="orange",
        help="报价程序预置喷塑选项；颜色单独填写。")
    display_color = fields.Char(string="颜色", default="RAL7035 浅灰")
    orientation_data = fields.Json(string="图纸页面方向", copy=False, readonly=True)
    orientation_state = fields.Selection(
        [("queued","旋正排队中"),("processing","旋正中"),("ready","旋正完成"),("failed","旋正未完成")],
        default="queued", copy=False, readonly=True, index=True)
    orientation_started_at = fields.Datetime(copy=False, readonly=True)
    orientation_token = fields.Char(copy=False, readonly=True)
    dimension_assist_data = fields.Json(string="辅助尺寸复核", copy=False)
    door_type = fields.Char(string="门型")
    selection_notes = fields.Text(string="附件选配与技术要求")
    accessory_selection_data = fields.Json(string="附件选配", copy=False)
    source_text = fields.Text(string="图纸文字", readonly=True, copy=False)
    order_line_id = fields.Many2one(
        "sale.order.line", string="关联明细", ondelete="set null", check_company=True,
        domain="[('order_id', '=', order_id), ('display_type', '=', False)]",
    )
    reviewed_by = fields.Many2one("res.users", string="复核人员", readonly=True, copy=False)
    reviewed_at = fields.Datetime(string="复核时间", readonly=True, copy=False)
    selection_row_hidden = fields.Boolean(default=False, copy=False)
    can_edit_selection = fields.Boolean(compute="_compute_can_edit_selection")
    recognition_state = fields.Selection(
        [("idle", "待识别"), ("queued", "排队中"), ("processing", "识别中"),
         ("review", "待复核"), ("done", "已复核"), ("failed", "识别失败")],
        string="识别状态", default="idle", required=True, readonly=True, copy=False,
    )
    recognition_token = fields.Char(readonly=True, copy=False)
    recognition_started_at = fields.Datetime(readonly=True, copy=False)
    recognition_finished_at = fields.Datetime(string="识别完成时间", readonly=True, copy=False)
    recognition_data = fields.Json(readonly=True, copy=False)
    recognition_completed_pages = fields.Integer(string="已处理页数", readonly=True, copy=False)
    recognition_error = fields.Text(string="识别提示", readonly=True, copy=False)
    recognition_candidate_ids = fields.One2many(
        "sale.order.drawing.candidate", "drawing_id", string="全部识别项目", readonly=True, copy=False,
    )
    active_recognition_id = fields.Many2one(
        "sale.order.drawing.candidate", string="识别项目", ondelete="set null", copy=False,
        domain="[('drawing_id', '=', id), ('recognition_token', '=', recognition_token)]",
    )
    recognition_summary = fields.Text(related="active_recognition_id.evidence_summary", string="识别依据")
    drawing_recognition_pending = fields.Boolean(compute="_compute_recognition_progress")
    drawing_recognition_version = fields.Char(compute="_compute_recognition_progress")
    file_data_page = fields.Integer(related="active_recognition_id.page_number", string="原图页码")

    @api.depends("recognition_state", "recognition_token", "recognition_completed_pages", "state", "orientation_state", "orientation_data")
    def _compute_recognition_progress(self):
        for drawing in self:
            drawing.drawing_recognition_pending = drawing.recognition_state in ("queued", "processing") or drawing.orientation_state in ("queued", "processing")
            drawing.drawing_recognition_version = f"{drawing.recognition_state}:{drawing.recognition_token}:{drawing.recognition_completed_pages}:{drawing.orientation_state}:{len((drawing.orientation_data or {}).get("pages",{}))}:{drawing.state}"

    @api.readonly
    def get_drawing_recognition_progress(self):
        self.ensure_one()
        self.check_access("read")
        return {"version": self.drawing_recognition_version}

    @api.readonly
    def get_dimension_view(self, page, point, rotation=0, orientation=0, rect=None):
        """Read labels inside a manually selected view without writing dimensions."""
        self.ensure_one()
        self.check_access("read")
        if self.file_kind not in ("pdf", "image"):
            raise UserError("请在 PDF 或图片预览中拖动框选视图。")
        if (type(page) is not int or not 1 <= page <= max(1, self.page_count)
                or rotation not in (0, 90, 180, 270) or orientation not in (0, 90, 180, 270)
                or not isinstance(point, list) or len(point) != 2
                or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1 for v in point)):
            raise ValidationError("图纸页码或点击坐标无效。")
        if self.file_kind == "image" and page != 1:
            raise ValidationError("请点选当前预览的图片页。")
        if rect is not None and (
                not isinstance(rect,list) or len(rect)!=4
                or any(type(v) not in (int,float) or not math.isfinite(v) for v in rect)
                or min(rect[:2])<0 or min(rect[2:])<.005
                or rect[0]+rect[2]>1.000001 or rect[1]+rect[3]>1.000001):
            raise ValidationError("框选范围无效，请重新拖动框选。")
        settings = self._recognition_configuration()
        content = self.file_data.content
        import psutil
        with TemporaryDirectory(prefix="dimension-", dir=settings["workspace"]) as folder:
            path = Path(folder) / ("drawing" + PurePath(self.name).suffix.lower())
            path.write_bytes(content)
            payload = {**settings, "path": str(path), "page": page, "point": point,
                       "rotation": rotation, "orientation": orientation, "rect": rect}
            process = subprocess.Popen(
                [sys.executable, "-c", _DRAWING_DIMENSION_WORKER], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**os.environ,"PYTHONIOENCODING":"utf-8","PYTHONDONTWRITEBYTECODE":"1"},
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
            )
            try:
                stdout, stderr = process.communicate(json.dumps(payload,ensure_ascii=False).encode("utf-8"),timeout=55)
                prefix=b"ODOO_DIMENSION_RESULT="
                line=next((line for line in reversed(stdout.splitlines()) if line.startswith(prefix)),None)
                if process.returncode or line is None:
                    _logger.warning("Dimension reading failed for drawing %s: %s",self.id,stderr.decode("utf-8",errors="replace")[-1800:])
                    raise UserError("当前视图读取未完成，请重新框选或手工填写尺寸。")
                output=json.loads(line[len(prefix):])
                if output.get("error"):
                    raise UserError(output["error"])
                output["file_sha256"]=sha256(content).hexdigest()
                output["candidate_id"]=self.active_recognition_id.id or 0
                return output
            except subprocess.TimeoutExpired as error:
                raise UserError("本次尺寸读取超时，请重试或手工填写。") from error
            finally:
                if process.poll() is None:
                    for child in reversed(psutil.Process(process.pid).children(recursive=True)):
                        try: child.kill()
                        except psutil.NoSuchProcess: pass
                    process.kill()
                    process.communicate(timeout=10)

    @api.readonly
    def get_drawing_orientation(self, page=1):
        self.ensure_one()
        self.check_access("read")
        if (self.file_kind not in ("pdf","image") or type(page) is not int
                or not 1<=page<=max(1,self.page_count) or self.file_kind=="image" and page!=1):
            raise ValidationError("图纸页码无效。")
        data=self.orientation_data or {}
        result=(data.get("pages") or {}).get(str(page))
        return {**(result or {"angle":None,"confirmed":False}),
                "state":"ready" if result else self.orientation_state,
                "page":page}

    def _compute_drawing_orientation(self, digest, page):
        settings=self._recognition_configuration()
        import psutil
        with TemporaryDirectory(prefix="orientation-",dir=settings["workspace"]) as folder:
            path=Path(folder)/("drawing"+PurePath(self.name).suffix.lower())
            path.write_bytes(self.file_data.content)
            payload={**settings,"path":str(path),"page":page}
            process=subprocess.Popen([sys.executable,"-c",_DRAWING_ORIENTATION_WORKER],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                env={**os.environ,"PYTHONIOENCODING":"utf-8","PYTHONDONTWRITEBYTECODE":"1"},
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            try:
                stdout,stderr=process.communicate(json.dumps(payload,ensure_ascii=False).encode("utf-8"),timeout=55)
                prefix=b"ODOO_ORIENTATION_RESULT="
                line=next((line for line in reversed(stdout.splitlines()) if line.startswith(prefix)),None)
                if process.returncode or line is None:
                    _logger.warning("Drawing orientation failed for drawing %s: %s",self.id,stderr.decode("utf-8",errors="replace")[-1200:])
                    raise UserError("当前页自动旋正未完成，可以继续查看原图。")
                result=json.loads(line[len(prefix):]);result["file_sha256"]=digest;result["page"]=page
                return result
            except subprocess.TimeoutExpired as error:
                raise UserError("当前页自动旋正超时，可以继续查看原图。") from error
            finally:
                if process.poll() is None:
                    for child in reversed(psutil.Process(process.pid).children(recursive=True)):
                        try:child.kill()
                        except psutil.NoSuchProcess:pass
                    process.kill();process.communicate(timeout=10)

    @api.model
    def _cron_orient_drawings(self):
        stale=self.search([("orientation_state","=","processing"),
            ("orientation_started_at","<",fields.Datetime.now()-timedelta(minutes=5))])
        if stale:
            super(SaleOrderDrawing,stale).write({"orientation_state":"queued"})
        self.env["ir.cron"]._commit_progress(remaining=self.search_count([("orientation_state","=","queued")]))
        while True:
            self.env.cr.execute("SELECT id FROM sale_order_drawing WHERE orientation_state='queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1")
            row=self.env.cr.fetchone()
            if not row:return
            drawing=self.browse(row[0])
            token=drawing.orientation_token
            digest=sha256(drawing.file_data.content).hexdigest()
            pages=max(1,drawing.page_count) if drawing.file_kind=="pdf" else 1
            super(SaleOrderDrawing,drawing).write({"orientation_state":"processing","orientation_started_at":fields.Datetime.now()})
            self.env["ir.cron"]._commit_progress()
            for page in range(1,pages+1):
                try:
                    result=drawing._compute_drawing_orientation(digest,page) if drawing.file_kind in ("pdf","image") else {"angle":None,"confirmed":False}
                except Exception:
                    _logger.exception("Background orientation failed for drawing %s page %s",drawing.id,page)
                    result={"angle":None,"confirmed":False,"error":True}
                # A replacement/deletion while the subprocess runs must never
                # publish old directions onto the new attachment.
                self.env.cr.commit();drawing.invalidate_recordset()
                if not drawing.exists() or drawing.orientation_token!=token:break
                data=drawing.orientation_data or {"file_sha256":digest,"pages":{}}
                data["pages"][str(page)]=result
                super(SaleOrderDrawing,drawing).write({"orientation_data":data,
                    "orientation_state":"ready" if page==pages else "processing"})
                self.env["ir.cron"]._commit_progress()
            if drawing.exists() and drawing.recognition_state=="queued":
                self.env.ref("jn_sale_cabinet.ir_cron_drawing_recognition")._trigger()
            if not self.env["ir.cron"]._commit_progress(1):return

    @staticmethod
    def _accessory_name_overlap(name, text):
        # Coverage is relative to the accessory name, not the entire drawing.
        # Count Chinese characters with multiplicity, independently of order;
        # numbers/model codes do not inflate the score.
        name_chars=re.findall(r"[\u3400-\u9fff]",unicodedata.normalize("NFKC",str(name or "")))
        text_counts=Counter(re.findall(r"[\u3400-\u9fff]",unicodedata.normalize("NFKC",str(text or ""))))
        common=Counter(name_chars)&text_counts
        count=sum(common.values())
        total=len(name_chars)
        if not total or count*100<total*60:
            return None
        evidence=[]
        for char in name_chars:
            if common[char]:
                evidence.append(char)
                common[char]-=1
        return {"text":"".join(evidence),"matched_count":count,
                "name_count":total,"rate":round(count*100/total,1)}

    def _drawing_accessory_catalog(self):
        self.ensure_one()
        return self._accessory_catalog_for_company(self.company_id)

    @api.model
    def _accessory_catalog_for_company(self, company):
        return self.env["product.template"]._accessory_catalog_for_company(company)

    @api.readonly
    def get_drawing_accessory_catalog(self):
        self.ensure_one()
        self.check_access("read")
        return list(self._drawing_accessory_catalog().values())

    @api.readonly
    def get_drawing_accessories(self, candidate_id=0, manual_names=None):
        """Match readable drawing text against current accessory catalog names."""
        self.ensure_one()
        self.check_access("read")
        if type(candidate_id) is not int or candidate_id<0:
            raise ValidationError("识别项目无效。")
        candidate=self.env["sale.order.drawing.candidate"].browse(candidate_id).exists()
        if candidate_id and (not candidate or candidate.drawing_id!=self
                             or candidate.recognition_token!=self.recognition_token):
            raise ValidationError("请选择当前图纸的识别项目。")
        raw=(candidate.raw_result or {}) if candidate else {}
        text=raw.get("raw_text") or raw.get("text")
        if not text:
            pages=(self.recognition_data or {}).get("pages",[])
            if candidate:
                pages=[page for page in pages if page.get("source_page_number")==candidate.page_number]
            text="\n".join(str(page.get("raw_text") or page.get("text") or "") for page in pages)
        text=text or self.source_text or ""
        catalog=self._drawing_accessory_catalog()
        saved=self.accessory_selection_data or {}
        saved=saved if saved.get("candidate_id",0)==candidate_id else {}
        choices=saved.get("choices",{})
        manual_names=saved.get("manual_names",[]) if manual_names is None else manual_names
        if (not isinstance(manual_names,list) or len(manual_names)>1000
                or any(not isinstance(name,str) for name in manual_names)):
            raise ValidationError("手动附件数据无效，请从附件库重新选择。")
        manual_names=set(manual_names)
        items=[]
        for name,entry in catalog.items():
            overlap=self._accessory_name_overlap(name,text)
            if overlap or name in manual_names:
                items.append({**entry,"overlap":overlap["text"] if overlap else "",
                              "match_rate":overlap["rate"] if overlap else None,
                              "matched_count":overlap["matched_count"] if overlap else 0,
                              "name_count":overlap["name_count"] if overlap else 0,
                              "source":"manual" if name in manual_names else "drawing",
                              "selected":choices.get(name,True)})
        return {"items":items,"candidate_id":candidate_id,
                "pending":self.recognition_state in ("queued","processing"),
                "recognition_token":self.recognition_token}

    @api.constrains("accessory_selection_data")
    def _check_accessory_selection_data(self):
        for drawing in self.filtered("accessory_selection_data"):
            self._validate_accessory_selection_data(drawing.accessory_selection_data)

    @api.model
    def _validate_accessory_selection_data(self, data):
        if (not isinstance(data,dict) or data.get("version")!=1
                or type(data.get("candidate_id",0)) is not int
                or data.get("candidate_id",0)<0
                or not isinstance(data.get("choices"),dict)
                or not isinstance(data.get("manual_names",[]),list)
                or any(not isinstance(name,str) or not name.strip()
                       for name in data.get("manual_names",[]))
                or len(data.get("manual_names",[]))>1000
                or len(json.dumps(data))>100000
                or any(not isinstance(name,str) or type(selected) is not bool
                       for name,selected in data["choices"].items())):
            raise ValidationError("附件选配数据无效，请重新勾选。")

    @api.constrains("dimension_assist_data")
    def _check_dimension_assist_data(self):
        for drawing in self.filtered("dimension_assist_data"):
            data=drawing.dimension_assist_data
            if (not isinstance(data,dict) or data.get("version") != 1
                    or len(json.dumps(data)) > 100000):
                raise ValidationError("辅助尺寸复核数据无效。")

    @api.depends("name")
    def _compute_file_kind(self):
        for drawing in self:
            extension = PurePath(drawing.name or "").suffix.lower()
            drawing.file_kind = (
                "pdf" if extension == ".pdf" else
                "cad" if extension in (".dwg", ".dxf") else "image"
            )

    @api.depends("page_count")
    def _compute_page_label(self):
        for drawing in self:
            drawing.page_label = f"{drawing.page_count} 页" if drawing.page_count else "—"

    @api.depends("order_id.state", "order_id.quotation_status", "order_id.locked")
    def _compute_can_edit_selection(self):
        for drawing in self:
            drawing.can_edit_selection = (
                drawing.order_id.state in ("draft", "sent")
                and drawing.order_id.quotation_status != "contract"
                and not drawing.order_id.locked
            )

    def _check_orders_editable(self, orders):
        orders.check_access("write")
        if any(order.state not in ("draft", "sent")
               or order.quotation_status == "contract" or order.locked for order in orders):
            raise UserError("当前单据已锁定，请在可编辑的报价单中修改图纸与选型。")

    @api.model
    def _series_from_product(self, product):
        cabinet = self.env.ref("jn_sale_catalog.jingneng_product_category_cabinet", raise_if_not_found=False)
        if product:
            series = product.jingneng_catalog_series
            if product.categ_id == cabinet and series in dict(DRAWING_PRODUCT_SERIES):
                return series
            # The installed demonstration predates the classified product catalog.
            legacy = (product.default_code or "").removeprefix("JN-DEMO-")
            if product.default_code in ("JN-DEMO-JA", "JN-DEMO-JP"):
                return legacy
        return False

    def _prepare_product_series_values(self, vals):
        values = dict(vals)
        if "product_series" not in values and "product_template_id" not in values:
            return values
        if "product_template_id" in values:
            product = self.env["product.template"].browse(values["product_template_id"]).exists()
        else:
            product = self.product_template_id if len(self) == 1 else self.env["product.template"]
        series = self._series_from_product(product)
        chosen = values.get("product_series")
        if chosen:
            if chosen not in dict(DRAWING_PRODUCT_SERIES):
                raise ValidationError("请选择已有的 11 个选型系列。")
            if chosen != series:
                values["product_template_id"] = False
        elif values.get("product_template_id"):
            if not series:
                raise ValidationError("产品类型请选择 JA、JC、JE、JK、JM、JP、JP WIDE、JQ、JS、JS WIDE 或操作台。")
            values["product_series"] = series
        elif "product_series" in values:
            values["product_template_id"] = False
        else:
            values["product_series"] = False
        return values

    @api.model_create_multi
    def create(self, vals_list):
        # Keep the native form's one-record create contract. Additional drawings
        # are created in this same transaction, so a bad file rolls back the batch.
        prepared, batches = [], []
        for original in vals_list:
            vals = dict(original)
            uploads = vals.pop("upload_files", None)
            if uploads:
                if not isinstance(uploads,list) or any(
                        not isinstance(item,dict) or not isinstance(item.get("name"),str)
                        or not item["name"].strip() or not isinstance(item.get("content"),str)
                        or not item["content"] for item in uploads):
                    raise ValidationError("待上传文件数据无效，请重新选择图纸。")
                first = uploads[0]
                vals.update(name=first["name"],file_data={"filename":first["name"],"content":first["content"]})
            prepared.append(self._prepare_cabinet_values(self._prepare_product_series_values(vals)))
            batches.append(uploads[1:] if uploads else [])
        vals_list = prepared
        orders = self.env["sale.order"].browse([
            vals.get("order_id") or self.env.context.get("default_order_id") for vals in vals_list
        ])
        self._check_orders_editable(orders)
        records = super().create([
            {**{key: value for key, value in vals.items() if not key.startswith(("recognition_","orientation_"))},
             "state": "pending", "recognition_state": "idle"} for vals in vals_list
        ])
        records._inspect_files()
        extra_values = [
            {"order_id":record.order_id.id,"name":file["name"],
             "file_data":{"filename":file["name"],"content":file["content"]}}
            for record,files in zip(records,batches) for file in files
        ]
        if extra_values:
            self.create(extra_values)
        return records

    def write(self, vals):
        if any(key.startswith(("recognition_","orientation_")) for key in vals):
            raise AccessError("识别结果由后台任务保存。")
        self._check_orders_editable(self.order_id)
        if "order_id" in vals:
            self._check_orders_editable(self.env["sale.order"].browse(vals["order_id"]))
        selection=vals.get("accessory_selection_data")
        if isinstance(selection,dict) and not selection.get("candidate_id") and "active_recognition_id" not in vals:
            if len(self)>1:
                return all(record.write(vals) for record in self)
            if self.active_recognition_id:
                vals={**vals,"accessory_selection_data":{**selection,"candidate_id":self.active_recognition_id.id}}
        if len(self) > 1 and set(vals).intersection(self._selection_field_names()):
            return all(record.write(vals) for record in self)
        vals = self._prepare_cabinet_values(self._prepare_product_series_values(vals))
        if "file_data" in vals or "name" in vals:
            vals = dict(vals, dimension_assist_data=False, accessory_selection_data=False)
        if any(key in vals for key in (
            "name", "file_data", "order_id", "order_line_id", "product_series", "product_template_id", "quantity", "width_mm", "depth_mm",
            "height_mm", "material", "thickness_mm", "coating_type", "display_color", "door_type", "selection_notes", "accessory_selection_data", "width_expression", "cabinet_configuration",
        )):
            vals = dict(vals, state="pending", reviewed_by=False, reviewed_at=False)
        if vals.get("state") == "confirmed":
            vals = dict(vals, reviewed_by=self.env.user.id, reviewed_at=fields.Datetime.now())
        result = super().write(vals)
        if "file_data" in vals or "name" in vals:
            self._inspect_files()
        elif "active_recognition_id" not in vals and any(key in vals for key in self._selection_field_names()):
            self._save_candidate_selection()
        elif vals.get("state") == "confirmed":
            self._save_candidate_selection()
        return result

    @api.ondelete(at_uninstall=False)
    def _unlink_only_editable(self):
        self._check_orders_editable(self.order_id)

    def _inspect_files(self):
        from PIL import Image
        from PyPDF2 import PdfReader

        allowed = {".pdf", ".dwg", ".dxf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
        for drawing in self:
            extension = PurePath(drawing.name).suffix.lower()
            if extension not in allowed:
                raise ValidationError("请上传 PDF、DWG、DXF 或常用图片格式。")
            content = drawing.file_data.content
            if not content:
                raise ValidationError("图纸文件为空，请重新上传。")
            pages = 0
            text = ""
            if extension == ".pdf":
                try:
                    reader = PdfReader(BytesIO(content))
                    pages = len(reader.pages)
                    extracted = []
                    for page in reader.pages:
                        extracted.append(page.extract_text() or "")
                        if sum(map(len, extracted)) >= 120000:
                            break
                    text = "\n".join(extracted)[:120000]
                except Exception as error:
                    raise ValidationError("无法读取此 PDF，请检查文件是否损坏或已加密。") from error
            elif extension not in (".dwg", ".dxf"):
                try:
                    with Image.open(BytesIO(content)) as image:
                        pages = getattr(image, "n_frames", 1)
                        image.verify()
                except Exception as error:
                    raise ValidationError("无法读取此图片，请检查文件内容。") from error
            super(SaleOrderDrawing, drawing).write({
                "page_count": pages, "source_text": text, "state": "pending",
            })
            super(SaleOrderDrawing,drawing).write({
                "orientation_data":False,"orientation_state":"queued",
                "orientation_started_at":False,"orientation_token":uuid.uuid4().hex,
            })
            self.env.ref("jn_sale_cabinet.ir_cron_drawing_orientation")._trigger()
            drawing._queue_recognition()

    @api.constrains("order_line_id", "order_id")
    def _check_linked_order(self):
        for drawing in self:
            if drawing.order_line_id and drawing.order_line_id.order_id != drawing.order_id:
                raise ValidationError("关联明细必须属于当前报价单。")

    @api.constrains("state", "product_series", "product_template_id", "quantity", "width_mm", "depth_mm",
                    "height_mm", "thickness_mm", "material")
    def _check_confirmed_selection(self):
        for drawing in self.filtered(lambda record: record.state == "confirmed"):
            if not drawing.product_series or not math.isfinite(drawing.quantity) or drawing.quantity <= 0:
                raise ValidationError("请选择产品类型，并填写大于零的数量。")
            dimensions = [drawing.width_mm, drawing.depth_mm, drawing.height_mm, drawing.thickness_mm]
            if not drawing.material or any(not math.isfinite(value) or value <= 0 for value in dimensions):
                raise ValidationError("机箱机柜选型需要填写宽度、深度、高度、材质和料厚。")

    def action_open_selection(self):
        self.ensure_one()
        self.check_access("read")
        return {
            "name": "图纸与选型",
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "views": [(self.env.ref("jn_sale_ui.sale_order_drawing_selection_form").id, "form")],
            "target": "new",
            "context": {**self.env.context, "dialog_size": "extra-large"},
        }

    def action_confirm_selection(self):
        self.check_access("write")
        self.write({
            "state": "confirmed", "reviewed_by": self.env.user.id,
            "reviewed_at": fields.Datetime.now(),
        })
        for drawing in self:
            drawing._sync_selection_order_line()
        return {"type": "ir.actions.act_window_close"}

    def _sync_selection_order_line(self):
        self.ensure_one()
        candidate = self.active_recognition_id
        line = self.order_id._selection_line_for_candidate(candidate) if candidate else self.order_line_id
        product = self.product_template_id
        if not product:
            cabinet = self.env.ref("jn_sale_catalog.jingneng_product_category_cabinet", raise_if_not_found=False)
            product = self.env["product.template"].search([
                ("jingneng_catalog_series", "=", self.product_series),
                ("categ_id", "=", cabinet.id), ("sale_ok", "=", True),
                ("company_id", "in", [False, self.company_id.id]),
            ], limit=1)
        if not product and self.product_series in ("JA", "JP"):
            product = self.env["product.template"].search([
                ("default_code", "=", "JN-DEMO-" + self.product_series), ("sale_ok", "=", True),
                ("company_id", "in", [False, self.company_id.id]),
            ], limit=1)
        if not product or not product.product_variant_id:
            raise UserError("此系列尚未关联销售产品，请先维护产品目录。")
        values = {name: self[name] for name in self._selection_field_names()
                  if name not in ("product_template_id", "dimension_assist_data")}
        if values.get("accessory_selection_data"):
            values["accessory_selection_data"] = {**values["accessory_selection_data"], "candidate_id": 0}
        result = self.order_id._save_selection_line({
            **values, "product_id": product.product_variant_id.id, "line_id": line.id,
        }, from_drawing=True)
        line = self.env["sale.order.line"].browse(result["line_id"])
        line.write({"selection_drawing_id": self.id, "selection_candidate_id": candidate.id})
        super(SaleOrderDrawing, self).write({"order_line_id": line.id})
        if candidate:
            candidate.sudo().write({"excluded_from_quote": False})

    @api.model
    def _selection_field_names(self):
        return (
            "product_series", "product_template_id", "quantity", "width_mm", "depth_mm", "height_mm",
            "material", "thickness_mm", "coating_type", "display_color", "door_type", "selection_notes", "dimension_assist_data", "accessory_selection_data",
            "width_expression", "cabinet_configuration",
        )

    def _prepare_cabinet_values(self, vals):
        keys = ("product_series", "width_mm", "width_expression", "cabinet_configuration", "door_type",
                "depth_mm", "height_mm", "material", "thickness_mm", "coating_type", "accessory_selection_data")
        if not set(vals).intersection(keys):
            return vals
        current = {name: self[name] for name in keys} if len(self) == 1 else {}
        if "width_mm" in vals and "width_expression" not in vals:
            if len((current.get("cabinet_configuration") or {}).get("cabinets", [])) > 1:
                if not math.isclose(float(vals["width_mm"] or 0), current.get("width_mm") or 0):
                    raise ValidationError("当前为并柜，请在宽度栏逐柜修改宽度，不能用一个总宽覆盖柜位。")
            else:
                current["width_expression"] = f"{float(vals['width_mm']):g}" if vals["width_mm"] else ""
        current.update({key: vals[key] for key in keys if key in vals})
        if "door_type" in vals and "cabinet_configuration" not in vals:
            config = dict(current.get("cabinet_configuration") or {})
            cabinets = [dict(c) for c in config.get("cabinets", [])]
            if len(cabinets) == 1:
                cabinets[0].update(door_type=vals["door_type"], door_manual=True)
                current["cabinet_configuration"] = {**config, "cabinets": cabinets}
        normalized = _normalize_cabinet_values(current)
        output = {**vals, **{name: normalized[name] for name in
                            ("width_mm", "width_expression", "cabinet_configuration", "door_type")}}
        if normalized.get("accessory_selection_data"):
            output["accessory_selection_data"] = normalized["accessory_selection_data"]
        return output

    @api.onchange("width_expression", "cabinet_configuration", "product_series", "depth_mm", "height_mm",
                  "material", "thickness_mm", "coating_type", "accessory_selection_data")
    def _onchange_cabinet_configuration(self):
        for drawing in self:
            drawing.update(drawing._prepare_cabinet_values({name: drawing[name] for name in
                ("width_expression", "cabinet_configuration", "product_series", "depth_mm", "height_mm",
                 "material", "thickness_mm", "coating_type", "accessory_selection_data")}))

    def _current_recognition_candidates(self):
        self.ensure_one()
        return self.recognition_candidate_ids.filtered(
            lambda candidate: candidate.recognition_token == self.recognition_token
        )

    @api.constrains("active_recognition_id", "recognition_token")
    def _check_active_recognition(self):
        for drawing in self:
            candidate = drawing.active_recognition_id
            if candidate and (candidate.drawing_id != drawing
                              or candidate.recognition_token != drawing.recognition_token):
                raise ValidationError("请选择当前图纸本次识别返回的项目。")

    def _save_candidate_selection(self):
        for drawing in self.filtered("active_recognition_id"):
            candidate = drawing.active_recognition_id
            values = {name: drawing[name] for name in drawing._selection_field_names()}
            values["product_template_id"] = drawing.product_template_id.id or False
            candidate.sudo().write({
                "review_values": values,
                "review_state": drawing.state,
                "reviewed_by": drawing.reviewed_by.id or False,
                "reviewed_at": drawing.reviewed_at or False,
            })
            if drawing.recognition_state in ("review", "done"):
                completed = all(item.review_state == "confirmed"
                                for item in drawing._current_recognition_candidates().filtered(lambda c: not c.excluded_from_quote))
                super(SaleOrderDrawing, drawing).write({
                    "recognition_state": "done" if completed else "review",
                })

    def action_apply_recognition(self):
        self.ensure_one()
        self.check_access("write")
        self._check_orders_editable(self.order_id)
        candidate = self.active_recognition_id
        self._check_active_recognition()
        if not candidate:
            raise UserError("请先选择一个识别项目。")
        values = dict.fromkeys(self._selection_field_names(), False)
        values.update(coating_type=self.coating_type,display_color=self.display_color)
        values.update(quantity=0, width_mm=0, depth_mm=0, height_mm=0, thickness_mm=0)
        if candidate.review_values:
            values.update(candidate.review_values)
            product = self.env["product.template"].browse(values.get("product_template_id")).exists()
            if not values.get("product_series") and product and not self._series_from_product(product):
                values["product_template_id"] = False
        else:
            proposed = candidate.suggested_values or {}
            values.update({name: proposed[name] for name in self._selection_field_names()
                           if name in proposed})
            code = proposed.get("product_code")
            if code:
                product = self.env["product.template"].search([("default_code", "=", code)], limit=2)
                if len(product) == 1:
                    values["product_template_id"] = product.id
            attachments = candidate.attachment_names or []
            if attachments:
                values["selection_notes"] = "附件建议（数量待核对）：" + "、".join(attachments)
        values.update(state="pending", reviewed_by=False, reviewed_at=False)
        self.write(values)
        return True

    def _queue_recognition(self):
        for drawing in self:
            super(SaleOrderDrawing, drawing).write({
                "selection_row_hidden": False,
                "recognition_state": "queued", "recognition_token": uuid.uuid4().hex,
                "recognition_started_at": False, "recognition_finished_at": False,
                "recognition_data": False, "recognition_error": False,
                "recognition_completed_pages": 0, "active_recognition_id": False,
                "accessory_selection_data":{**drawing.accessory_selection_data,"candidate_id":0} if drawing.accessory_selection_data else False,
            })
        if any(drawing.orientation_state=="ready" for drawing in self):
            self.env.ref("jn_sale_cabinet.ir_cron_drawing_recognition")._trigger()

    def action_recognize(self):
        self.check_access("write")
        self._check_orders_editable(self.order_id)
        self.filtered(lambda drawing: drawing.recognition_state not in ("queued", "processing"))._queue_recognition()
        return True

    def action_cancel_recognition(self):
        self.check_access("write")
        self._check_orders_editable(self.order_id)
        for drawing in self.filtered(lambda drawing: drawing.recognition_state in ("queued", "processing")):
            super(SaleOrderDrawing, drawing).write({
                "recognition_state": "idle", "recognition_token": uuid.uuid4().hex,
                "recognition_error": "已取消识别，可重新开始。",
                "active_recognition_id": False,
                "accessory_selection_data":{**drawing.accessory_selection_data,"candidate_id":0} if drawing.accessory_selection_data else False,
            })
        return True

    @api.model
    def _recognition_configuration(self):
        parameters = self.env["ir.config_parameter"].sudo()
        keys = ("client", "bundle", "dependencies", "pure_dependencies", "renderer", "converter", "workspace")
        settings = {key: parameters.get_str("sale.drawing_recognition." + key) or "" for key in keys}
        required = ("client", "bundle", "dependencies", "pure_dependencies", "workspace")
        if any(not settings[key] or not Path(settings[key]).exists() for key in required):
            raise UserError("识图运行库配置不完整，请检查原识图核心和转换组件。")
        return settings

    def _run_recognition_page(self, path, page_index, token, settings):
        self.ensure_one()
        import psutil

        payload = {**settings, "path": str(path), "page_index": page_index}
        process = subprocess.Popen(
            [sys.executable, "-c", _DRAWING_RECOGNITION_WORKER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        started = time.monotonic()
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        first = True
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(input=encoded if first else None, timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    self.env.cr.execute(
                        "SELECT recognition_token, recognition_state FROM sale_order_drawing WHERE id = %s",
                        (self.id,),
                    )
                    current = self.env.cr.fetchone()
                    # Odoo uses repeatable-read. Release the snapshot so cancellation is visible.
                    self.env.cr.commit()
                    if not current or current != (token, "processing"):
                        return None
                    if time.monotonic() - started > 180:
                        raise UserError("本页识别超过 3 分钟，请重试或检查原图。")
            if process.returncode:
                _logger.warning("Drawing recognition failed for drawing %s page %s: %s",
                                self.id, page_index + 1, stderr.decode("utf-8", errors="replace")[-2000:])
                raise UserError("本页识别未完成，请检查图纸或识图运行库后重试。")
            prefix = b"ODOO_RECOGNITION_RESULT="
            line = next((line for line in reversed(stdout.splitlines()) if line.startswith(prefix)), None)
            if line is None:
                raise UserError("识图程序未返回有效结果。")
            return json.loads(line[len(prefix):].decode("utf-8"))
        finally:
            if process.poll() is None:
                try:
                    children = psutil.Process(process.pid).children(recursive=True)
                    for child in reversed(children):
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass
                finally:
                    process.kill()
                    process.communicate(timeout=10)

    def _save_recognition_page(self, output, token):
        self.ensure_one()
        self.invalidate_recordset()
        if not self.exists() or self.recognition_token != token or self.recognition_state != "processing":
            return False
        previous = self.recognition_data or {"pages": [], "errors": []}
        merged = {**output,
                  "pages": previous.get("pages", []) + output.get("pages", []),
                  "errors": previous.get("errors", []) + output.get("errors", [])}
        merged.pop("candidates", None)
        candidates = []
        for index, candidate in enumerate(output.get("candidates", []), 1):
            candidates.append({
                "drawing_id": self.id, "recognition_token": token,
                "name": "第 %s 页 · %s · %s" % (candidate["page"], index, candidate["name"]),
                "page_number": candidate["page"],
                "suggested_values": candidate["suggested"],
                "evidence_summary": candidate["summary"],
                "attachment_names": candidate["attachment_names"],
                "raw_result": candidate["raw"],
            })
        created = self.env["sale.order.drawing.candidate"].sudo().create(candidates)
        values = {
            "recognition_data": merged, "recognition_completed_pages": self.recognition_completed_pages + 1,
            "source_text": "\n\n".join(
                "第 %s 页\n%s" % (page.get("source_page_number", "?"),
                                  page.get("raw_text") or page.get("text") or "")
                for page in merged["pages"]
            ),
        }
        if not self.active_recognition_id and created:
            values["active_recognition_id"] = created[0].id
            selection=self.accessory_selection_data
            if selection and not selection.get("candidate_id"):
                values["accessory_selection_data"]={**selection,"candidate_id":created[0].id}
        super(SaleOrderDrawing, self).write(values)
        return True

    @api.model
    def _cron_recognize_drawings(self):
        # Claim one file at a time. Commits release the HTTP-side editing transaction.
        stale = self.search([
            ("recognition_state", "=", "processing"),
            ("recognition_started_at", "<", fields.Datetime.now() - timedelta(minutes=20)),
        ])
        if stale:
            super(SaleOrderDrawing, stale).write({
                "recognition_state": "failed", "recognition_error": "识别任务中断，请重新识别。",
            })
        self.env["ir.cron"]._commit_progress(remaining=self.search_count([("recognition_state", "=", "queued"),("orientation_state","=","ready")]))
        while True:
            self.env.cr.execute(
                "SELECT id FROM sale_order_drawing WHERE recognition_state = 'queued' AND orientation_state = 'ready' "
                "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"
            )
            claimed = self.env.cr.fetchone()
            if not claimed:
                return
            drawing = self.browse(claimed[0])
            token, content, filename = drawing.recognition_token, drawing.file_data.content, drawing.name
            page_count = max(1, drawing.page_count)
            super(SaleOrderDrawing, drawing).write({
                "recognition_state": "processing", "recognition_started_at": fields.Datetime.now(),
            })
            self.env["ir.cron"]._commit_progress()
            try:
                settings = self._recognition_configuration()
                with TemporaryDirectory(prefix="drawing-", dir=settings["workspace"]) as folder:
                    path = Path(folder) / PurePath(filename).name
                    path.write_bytes(content)
                    for page_index in range(page_count):
                        try:
                            output = drawing._run_recognition_page(path, page_index, token, settings)
                        except (UserError, OSError, ValueError) as error:
                            output = {"pages": [], "errors": [{"page": page_index+1, "message": str(error)}]}
                        if output is None:
                            break
                        for attempt in range(3):
                            try:
                                saved = drawing._save_recognition_page(output, token)
                                break
                            except SerializationFailure:
                                self.env.cr.rollback()
                                if attempt == 2:
                                    raise
                        if not saved:
                            break
                        self.env["ir.cron"]._commit_progress()
                drawing.invalidate_recordset()
                if drawing.exists() and drawing.recognition_token == token and drawing.recognition_state == "processing":
                    candidates = drawing._current_recognition_candidates()
                    errors = (drawing.recognition_data or {}).get("errors", [])
                    super(SaleOrderDrawing, drawing).write({
                        "recognition_state": "review" if candidates else "failed",
                        "recognition_finished_at": fields.Datetime.now(),
                        "recognition_error": "\n".join(
                            "第 %s 页：%s" % (item["page"], item["message"]) for item in errors
                        ) or False,
                    })
            except Exception:
                self.env.cr.rollback()
                _logger.exception("Drawing recognition task failed for drawing %s", drawing.id)
                if drawing.exists() and drawing.recognition_token == token:
                    super(SaleOrderDrawing, drawing).write({
                        "recognition_state": "failed",
                        "recognition_error": "识别任务未完成，请检查运行库后重试。",
                        "recognition_finished_at": fields.Datetime.now(),
                    })
            if not self.env["ir.cron"]._commit_progress(1):
                return

class SaleOrderDrawingCandidate(models.Model):
    _name = "sale.order.drawing.candidate"
    _description = "图纸识别项目与复核证据"
    _order = "page_number, id"

    drawing_id = fields.Many2one("sale.order.drawing", required=True, ondelete="cascade", index=True)
    name = fields.Char(required=True)
    page_number = fields.Integer(string="页码", required=True)
    recognition_token = fields.Char(required=True, index=True)
    suggested_values = fields.Json(readonly=True)
    evidence_summary = fields.Text(readonly=True)
    attachment_names = fields.Json(readonly=True)
    raw_result = fields.Json(readonly=True)
    review_values = fields.Json(readonly=True)
    review_state = fields.Selection([("pending", "待复核"), ("confirmed", "已复核")], default="pending", readonly=True)
    reviewed_by = fields.Many2one("res.users", readonly=True)
    reviewed_at = fields.Datetime(readonly=True)
    excluded_from_quote = fields.Boolean(default=False)
