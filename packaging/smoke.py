import json, time, urllib.request, urllib.parse, urllib.error, sys
import pymupdf
base = "http://127.0.0.1:18973"
def get(path):
    with urllib.request.urlopen(base+path,timeout=6) as h:
        return h.read()
def upload(doc, name):
    with urllib.request.urlopen(urllib.request.Request(base+"/api/report_scan",data=doc,headers={"Content-Type":"application/pdf","Origin":base,"X-Report-Name":name}),timeout=10) as h:
        start=json.load(h)
    job=start['id']
    target="/api/report_scan?"+urllib.parse.urlencode({"id":job})
    deadline=time.monotonic()+130
    while time.monotonic() < deadline:
        info=json.loads(get(target))
        if info.get('status') == 'completed':
            mid=info['manifest_id']
            manifest=json.loads(get("/iiif/manifest/"+urllib.parse.quote(mid,safe="")+"/manifest.json"))
            assert len(manifest['items'])==1
            image=get("/iiif/image/"+urllib.parse.quote(mid,safe="")+"/1/full/max/0/default.jpg")
            assert image.startswith(b'\xff\xd8')
            return mid, manifest["items"][0]["id"]
        if info.get('status') == 'failed':
            raise RuntimeError(info)
        time.sleep(.6)
    raise TimeoutError(info)
assert json.loads(get("/health"))["startup_integrity"]=="ok"
assert b"catalog-desktop.css" in get("/")
for route in ("/api/catalog","/api/catalog_graph","/api/review_workbench"):
    json.loads(get(route))
print("APP clean library, homepage, catalog, graph, review queue: OK",flush=True)
native = pymupdf.open()
page=native.new_page()
for j in range(7):
    page.insert_text((66,95+j*33),"ARCHAEOHUB TEST SAMPLE: EXCAVATION CONTEXT M1:3",fontsize=14)
native.set_metadata({"title":"ArchaeoHub synthetic test"})
mid, canvas=upload(native.tobytes(),"ArchaeoHub-test-native.pdf")
data=get(urllib.parse.urlsplit(canvas).path + '/annotations/ocr.json')
assert b"EXCAVATION" in data
print("Native PDF import, IIIF image, OCR annotations: OK",flush=True)
scanned=pymupdf.open()
sheet=scanned.new_page()
sheet.insert_image(sheet.rect,stream=page.get_pixmap(dpi=210).tobytes("png"))
assert not sheet.get_text().strip()
img_mid,img_canvas=upload(scanned.tobytes(),"ArchaeoHub-test-raster.pdf")
result=get(urllib.parse.urlsplit(img_canvas).path + '/annotations/ocr.json')
assert b"EXCAVATION" in result or b"ARCHAEOHUB" in result, result[:240]
print("Image-only PDF import and actual OCR text: OK",flush=True)