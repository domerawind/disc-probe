"""Document-to-PNG adapter for both simulate CLI and the local editor API.

No optical model here: the light, spectra, fine sampling and tone mapping of a work
document are in simulate_a3.render() (A3 v3 textures, Disc Lab's optics). Requests are serialized to bound
CPU/memory while HTTP and the editor remain responsive.
"""
from collections import OrderedDict
import hashlib
import io
import json
import math
from pathlib import Path
import threading

from . import editor_ops, simulate, simulate_a3, texlib

_RENDER_LOCK=threading.Lock()


def pose_options(pose=None):
    pose={} if pose is None else pose
    if not isinstance(pose,dict):
        raise ValueError('invalid viewing pose')
    result={}
    for key,default in [('camera',simulate.CAMERA),('flash',simulate.FLASH)]:
        value=pose.get(key,default)
        if not isinstance(value,(list,tuple)) or len(value)!=3 or any(type(v) not in (int,float) or not math.isfinite(v) or abs(v)>100000 for v in value) or value[2]<=0:
            raise ValueError('camera and flash must have finite coordinates and positive height')
        result[key]=tuple(float(v) for v in value)
    rotation=pose.get('rotate',0)
    if type(rotation) not in (int,float) or not math.isfinite(rotation):
        raise ValueError('rotation must be finite')
    result['rotate']=float(rotation)%360
    # the practice discs' fitted scale of the along-track factor (design/pose-swatches.json); 1 = the plain model
    scale=pose.get('delta_scale',1.)  # explicit legacy-work compatibility; new geometry uses 1
    if type(scale) not in (int,float) or not .5<=scale<=1.5:
        raise ValueError('delta_scale must be between 0.5 and 1.5')
    result['delta_scale']=float(scale)
    return result


def png_bytes(image):
    output=io.BytesIO()
    image.save(output,format='PNG')
    return output.getvalue()


def burn_map(design, size, materials, table):
    import numpy as np
    from PIL import Image

    used = np.flatnonzero(np.bincount(design.ravel()))
    swatches = simulate_a3.burn_colours([materials[slot] for slot in used], table)
    c = (np.arange(size) + .5) * 120 / size - 60
    x, y = np.meshgrid(c, -c)
    linear = np.zeros((size, size, 3))
    for slot, share in simulate.coverage_iter(design, size, x, y):
        material = materials[slot]
        if slot == 0 or material['id'] == 'background':
            rgb = (218, 214, 205)
        elif material['spec'] == 'A5':
            rgb = (62, 60, 56)
        else:
            rgb = swatches.get(material['id'], (105, 105, 105))
        linear += share[..., None] * (np.asarray(rgb) / 255)**2.2
    return Image.fromarray(np.uint8(np.rint(np.clip(linear, 0, 1)**(1/2.2)*255)))


def mark_unseen_angles(image, pose, table, annulus):
    """Hatch out-of-table angles on the preview, outside the optical calculation and the burn labels."""
    import numpy as np
    from PIL import Image

    w,h = image.size
    col,row = np.arange(w)[None,:],np.arange(h)[:,None]
    x = (col+.5)*120/w-60
    y = 60-(row+.5)*120/h
    radius = np.hypot(x,y)
    dt = simulate.along_track(x,y,pose['camera'],pose['flash']) * pose['delta_scale']
    unseen = ((dt<table['delta'][0]) | (dt>table['delta'][-1])) & (radius>=annulus[0]) & (radius<annulus[1])
    period = max(6,round(w/60))
    stripe = (col+row)%period < max(1,period//5)
    rgb = np.array(image)
    rgb[unseen] = [18,20,23]
    rgb[unseen & stripe] = [78,80,84]
    return Image.fromarray(rgb)


def _apply_exposure_rgb(rgb, exposure):
    import numpy as np
    if not exposure:
        return rgb
    lin = np.power(np.clip(rgb.astype(np.float32) / 255.0, 0.0, 1.0), 2.2)
    lin = np.clip(lin * (2.0 ** float(exposure)), 0.0, 1.0)
    return np.rint(np.power(lin, 1.0 / 2.2) * 255.0).astype(np.uint8)


def _preview_viewing_for_pose(base_viewing, requested_pose, pose):
    viewing = dict(base_viewing)
    req = requested_pose if isinstance(requested_pose, dict) else {}
    if "mode" in req and req["mode"] in ("eye", "rig"):
        viewing["mode"] = req["mode"]
    if "camera" in req or "flash" in req:
        viewing["mode"] = "rig"
        viewing["camera"] = pose["camera"]
        viewing["flash"] = pose["flash"]
    if viewing.get("mode") == "rig":
        viewing.setdefault("camera", pose["camera"])
        viewing.setdefault("flash", pose["flash"])
        rotate_deg = float(pose.get("rotate", 0.0))
        if rotate_deg:
            import numpy as np
            from . import ladder_model
            rad = -math.radians(rotate_deg)
            viewing["camera"] = tuple(
                float(v) for v in ladder_model._rot_z(np.asarray(viewing["camera"], dtype=np.float64), rad)
            )
            viewing["flash"] = tuple(
                float(v) for v in ladder_model._rot_z(np.asarray(viewing["flash"], dtype=np.float64), rad)
            )
    elif viewing.get("mode") == "eye":
        base_rot = float(viewing.get("disc_rotation_deg", 0.0))
        viewing["disc_rotation_deg"] = (base_rot - float(pose.get("rotate", 0.0))) % 360.0
    return viewing


class Renderer:
    def __init__(self, colour_table_path=None, ladder_model=None):
        self.colour_table_path=colour_table_path
        self.ladder_model=ladder_model
        self.designs=OrderedDict()
        self.images=OrderedDict()
        self.palettes=OrderedDict()
        self.ladder_fields=OrderedDict()

    def set_ladder_model(self, ladder_model):
        """Update the active ladder model and clear cached previews and fields."""
        with _RENDER_LOCK:
            self.ladder_model = ladder_model
            self.images.clear()
            self.ladder_fields.clear()

    def _resolve_ladder_model(self, document, *, allow_missing=False):
        first_ladder = next(
            (a['colour'] for a in document['assignments'] if editor_ops.is_ladder_colour(a.get('colour'))),
            None,
        )
        model_src = self.ladder_model if self.ladder_model is not None else (first_ladder or {}).get('model')
        if allow_missing:
            try:
                obj = editor_ops._load_ladder_model(model_src)
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                return None, None
        else:
            obj = editor_ops._load_ladder_model(model_src)
        return obj, (obj.signature, bool(obj.is_spatial), id(obj))

    def _get_ladder_field(self, document, digest, size, quality, ladder_model_obj, ladder_model_key):
        preview_grid_size = min(size, 600) if quality == 'draft' else min(size, 1024)
        lf_key = (digest, preview_grid_size, ladder_model_key)
        lf = self.ladder_fields.get(lf_key)
        if lf is None:
            lf = editor_ops.compose_ladder(
                document,
                g=editor_ops.grid(preview_grid_size),
                ladder_model=ladder_model_obj,
            )
            if lf is not None:
                self.ladder_fields[lf_key] = lf
                while len(self.ladder_fields) > 8:
                    self.ladder_fields.popitem(last=False)
        else:
            self.ladder_fields.move_to_end(lf_key)
        return lf

    def _composite_ladder(self, image, document, digest, size, quality, ladder_model_obj, ladder_model_key,
                          *, raw_pose=None, pose=None, exposure=0, rotate_deg=0):
        import numpy as np
        from PIL import Image
        from . import ladder_solver

        lf = self._get_ladder_field(document, digest, size, quality, ladder_model_obj, ladder_model_key)
        if lf is None:
            return image
        pview = (_preview_viewing_for_pose(lf['viewing'], raw_pose, pose)
                 if pose is not None else (lf.get('viewing') or {'mode': 'eye'}))
        lrgb = ladder_solver.preview_field(
            lf['bands'],
            lf['mask'],
            ladder_model_obj,
            pview,
            spatial=lf.get('spatial'),
        )
        lrgb = _apply_exposure_rgb(lrgb, exposure)
        limg = Image.fromarray(lrgb, mode='RGB')
        lmask = Image.fromarray(lf['mask'].astype(np.uint8) * 255, mode='L')
        if limg.size != (size, size):
            limg = limg.resize((size, size), Image.Resampling.BILINEAR)
            lmask = lmask.resize((size, size), Image.Resampling.NEAREST)
        if rotate_deg:
            limg = limg.rotate(rotate_deg, resample=Image.Resampling.BILINEAR)
            lmask = lmask.rotate(rotate_deg, resample=Image.Resampling.NEAREST)
        base_arr = np.array(image.convert('RGB'))
        l_arr = np.array(limg)
        m_arr = np.array(lmask) >= 128
        base_arr[m_arr] = l_arr[m_arr]
        return Image.fromarray(base_arr, mode='RGB')

    def render(self,payload):
        if not isinstance(payload,dict):
            raise ValueError('invalid preview request')
        size=payload.get('size',420)
        quality=payload.get('quality','full')
        view=payload.get('view','lamp')
        if type(size) is not int or not 200<=size<=2048 or quality not in ('draft','full'):
            raise ValueError('preview size must be 200..2048 and quality draft or full')
        if view not in ('lamp', 'burn'):
            raise ValueError('preview view must be lamp or burn')
        exposure=payload.get('exposure',0)
        if type(exposure) not in (int,float) or not -3 <= exposure <= 3:
            raise ValueError('preview exposure must be between -3 and 3 stops')
        if not isinstance(payload.get('document'),dict):
            raise ValueError('invalid work document')
        document=editor_ops.validate(editor_ops.migrate(payload['document']))
        has_ladder = editor_ops.has_ladder(document)
        has_colour = any('colour' in a and not editor_ops.is_ladder_colour(a['colour']) for a in document['assignments'])
        raw_pose = payload.get('pose')
        requested_pose = raw_pose
        if has_colour:
            from .editor_colour import work_rig
            requested_pose = {**work_rig(document), **(requested_pose or {})} if requested_pose is None or isinstance(requested_pose,dict) else requested_pose
        pose=pose_options(requested_pose)
        digest=hashlib.sha256(json.dumps(document,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
        if has_colour:
            from .editor_colour import active_table
            table = active_table(document, self.colour_table_path)
            if 'delta_scale' not in requested_pose:
                pose['delta_scale'] = table.get('delta_scale', 1.)
            missing = {simulate_a3.canonical(m['spec']) for m in document['materials']} - table['specs'].keys()
            if missing:
                fallback = simulate_a3.load_table(simulate_a3.TABLE)
                if missing - fallback['specs'].keys():
                    fallback = simulate_a3.tables()
                table = {**table, 'fallback': fallback}
        else:
            table = simulate_a3.tables()
        ladder_model_obj = None
        ladder_model_key = None
        if has_ladder:
            ladder_model_obj, ladder_model_key = self._resolve_ladder_model(
                document, allow_missing=(view == 'burn'),
            )
        source = (table['source_key'], table.get('fallback', {}).get('source_key'))
        design_key = (digest, source) if has_colour else digest
        raw_pose_dict = raw_pose if isinstance(raw_pose, dict) else {}
        pose_override_key = (
            raw_pose_dict.get('mode'),
            'camera' in raw_pose_dict,
            'flash' in raw_pose_dict,
        )
        key=json.dumps([digest,pose,pose_override_key,size,quality,source,view,exposure,ladder_model_key],sort_keys=True,separators=(',',':'))
        meta=dict(document_hash=digest,size=size,quality=quality,cache_hit=False)
        with _RENDER_LOCK:
            if key in self.images:
                self.images.move_to_end(key)
                return self.images[key],dict(meta,cache_hit=True)
            design=self.designs.get(design_key)
            if design is None:
                design=editor_ops.compose(document, colour_table=table)
                # Retain ordinary 20 um works; very large grids may be rendered but
                # must not accumulate in a long-lived HTTP process.
                if design.nbytes<=72*1024*1024:
                    self.designs[design_key]=design
                    while sum(a.nbytes for a in self.designs.values())>96*1024*1024:
                        self.designs.popitem(last=False)
            else:
                self.designs.move_to_end(design_key)
            if view == 'burn':
                image = burn_map(design, size, document['materials'], table)
                if has_ladder and ladder_model_obj is not None:
                    image = self._composite_ladder(
                        image, document, digest, size, quality, ladder_model_obj, ladder_model_key,
                    )
            else:
                fitted = has_colour and table['fitted']
                image=simulate_a3.render(design,size,materials=document['materials'],fine=quality=='full',annulus_mm=document['annulus_mm'],table=table,exposure=exposure,
                                         diffraction_only=fitted,**pose)
                if fitted:
                    image = mark_unseen_angles(image, pose, table, document['annulus_mm'])
                if has_ladder:
                    image = self._composite_ladder(
                        image, document, digest, size, quality, ladder_model_obj, ladder_model_key,
                        raw_pose=raw_pose, pose=pose, exposure=exposure, rotate_deg=pose['rotate'],
                    )
            data=png_bytes(image)
            self.images[key]=data
            while len(self.images)>12 or sum(map(len,self.images.values()))>32*1024*1024:
                self.images.popitem(last=False)
            return data,meta

    def swatches(self,pose=None):
        pose=pose_options(pose)
        lib=texlib.library()
        key=json.dumps([pose,simulate_a3.tables()['source_key']],sort_keys=True)
        with _RENDER_LOCK:
            if key not in self.palettes:
                if lib:
                    result=self.texture_swatches(lib,pose)
                    self.palettes[key]=result
                    while len(self.palettes)>8:self.palettes.popitem(last=False)
                    return result
                palette=json.loads((Path(__file__).parent/'web/home/design/swatches.json').read_text(encoding='utf8'))
                colours=simulate_a3.swatches(list(palette['swatches'].values()),pose['camera'],pose['flash'],delta_scale=pose['delta_scale'])
                self.palettes[key]=dict(pose=pose,colours=colours,model='discprobe.simulate_a3 (A3 v3)',sample_mm=[40,0],
                                       burn=simulate_a3.burn_colours(list(palette['swatches'].values())))
                if len(self.palettes)>8:self.palettes.popitem(last=False)
            return self.palettes[key]

    def texture_swatches(self,lib,pose):
        import numpy as np
        mats=texlib.materials(lib)
        x,y=np.array([[40.]]),np.array([[0.]])
        cx,cy=simulate.unit(np.asarray(pose['camera']),x,y)
        lx,ly=simulate.unit(np.asarray(pose['flash']),x,y)
        delta=float(abs(cy[0,0]+ly[0,0])*pose['delta_scale'])
        for m in mats:
            m.update(texlib.metrics(m,delta))
            del m['colour']
        return dict(pose=pose,source='texlib',signature=str(lib['token']),materials=mats,
                    colours=simulate_a3.swatches(mats,pose['camera'],pose['flash'],delta_scale=pose['delta_scale']),
                    burn=simulate_a3.burn_colours(mats),delta=delta,sample_mm=[40,0],
                    model='discprobe.simulate_a3 (A3 v3)')


def lamp_tables(table=None):
    """One atomic response binds browser metadata and curves to the same source."""
    import base64
    import numpy as np
    t=simulate_a3.tables() if table is None else table
    c=['A5_PERIOD_UM','PITCH_UM','TEX_GAIN','DESATURATE','VEIL','VEIL_RGB','GLARE_GAIN',
       'RAINBOW_GAIN','ZERO_ORDER_DARK','OTHER_DARK','HUB_MM','EDGE_MM','FINE_SAMPLES']
    meta=dict(specs=list(t['specs']),signature=t['signature'],source_key=t['source_key'],
              delta_scale=t.get('delta_scale',1.), reference_y=simulate_a3.reference_y(t),
              delta=dict(first=float(t['delta'][0]),last=float(t['delta'][-1]),n=len(t['delta'])),
              cmf=dict(first_nm=float(t['cmf_nm'][0]),last_nm=float(t['cmf_nm'][-1]),
                       n=len(t['cmf_nm']),values=t['cmf'].ravel().tolist()),
              xyz_to_srgb=t['m'].ravel().tolist(),constants={k:getattr(simulate_a3,k) for k in c})
    return dict(meta=meta,xyz=base64.b64encode(np.asarray(t['xyz'],dtype='<f4').tobytes()).decode('ascii'))
