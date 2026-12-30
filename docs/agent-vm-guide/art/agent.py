import bpy as b, math as m, os
from mathutils import Vector

b.ops.wm.read_factory_settings(use_empty=True)
s = b.context.scene
s.render.engine = "CYCLES"
s.cycles.samples = 36
s.cycles.use_denoising = False
s.cycles.max_bounces = 5
s.render.resolution_x = s.render.resolution_y = 630
s.render.resolution_percentage = 100
s.render.film_transparent = True
s.view_settings.view_transform = "AgX"
s.view_settings.look = "AgX - Medium High Contrast"
w = b.data.worlds.new("Twilight")
s.world = w
w.use_nodes = True
w.node_tree.nodes["Background"].inputs[0].default_value = (0.055, 0.035, 0.18, 1)


def mat(name, c, rough=0.25, metal=0.2, em=0):
    a = b.data.materials.new(name)
    a.use_nodes = True
    n = a.node_tree.nodes.get("Principled BSDF")
    for k, x in [
        ("Base Color", (*c, 1)),
        ("Roughness", rough),
        ("Metallic", metal),
        ("Coat Weight", 0.34),
        ("Coat Roughness", 0.2),
        ("Emission Color", (*c, 1)),
        ("Emission Strength", em),
    ]:
        n.inputs[k].default_value = x
    return a


white = mat("Porcelain", (0.84, 0.85, 0.98), 0.235, 0.26)
shell = mat("Rim", (0.44, 0.41, 0.72), 0.32, 0.65)
ink = mat("Obsidian", (0.014, 0.009, 0.045), 0.265, 0.5)
face = mat("Visor", (0.002, 0.001, 0.010), 0.2, 0.38)
violet = mat("Iris", (0.24, 0.055, 0.95), 0.26, 0.48)
glow = mat("Lights", (0.34, 0.13, 1), 0.25, 0.06, 4)
eye = mat("Eyes", (0.36, 0.88, 1), 0.28, 0.1, 4)


def parent(name, loc, rot=(0, 0, 0)):
    p = b.data.objects.new(name, None)
    s.collection.objects.link(p)
    p.location = loc
    p.rotation_euler = rot
    return p


def finish(o, a, p):
    o.data.materials.append(a)
    for f in o.data.polygons:
        f.use_smooth = True
    o.parent = p
    return o


def box(loc, d, r, a, p, rot=(0, 0, 0)):
    b.ops.mesh.primitive_cube_add(size=1, location=loc)
    o = b.context.object
    o.dimensions = d
    b.ops.object.transform_apply(location=False, rotation=False, scale=True)
    bev = o.modifiers.new("Round", "BEVEL")
    bev.width = r
    bev.segments = 10
    mod = o.modifiers.new("Shading", "WEIGHTED_NORMAL")
    mod.keep_sharp = True
    o.rotation_euler = rot
    return finish(o, a, p)


def orb(loc, d, a, p, rot=(0, 0, 0)):
    b.ops.mesh.primitive_uv_sphere_add(
        segments=64, ring_count=32, radius=1, location=loc
    )
    o = b.context.object
    o.scale = d
    o.rotation_euler = rot
    return finish(o, a, p)


def cyl(loc, r, dep, a, p, rot=(0, 0, 0), be=0.035):
    b.ops.mesh.primitive_cylinder_add(
        vertices=80, depth=dep, radius=r, location=loc, rotation=rot
    )
    o = b.context.object
    bev = o.modifiers.new("Round", "BEVEL")
    bev.width = be
    bev.segments = 5
    mod = o.modifiers.new("Shading", "WEIGHTED_NORMAL")
    mod.keep_sharp = True
    return finish(o, a, p)


H = parent("Halo", (0, -0.02, 0.56), (-0.145, 0.045, -0.245))
T = parent("Torso", (0, 0, -0.76), (0, -0.045, -0.18))
box((0, 0, 0), (2.38, 1.67, 1.68), 0.68, white, H)
box((0, 0.1, 0.015), (2.397, 1.29, 1.70), 0.59, shell, H)
box((0, 0.14, 0.016), (2.40, 1.29, 1.71), 0.6, white, H)
box((0, -0.415, -0.045), (2.23, 1.03, 1.365), 0.51, ink, H)
box((0, -0.45, -0.045), (2.174, 1.02, 1.30), 0.502, face, H)
for i in [-1, 1]:
    orb((i * 0.432, -0.971, -0.074), (0.114, 0.045, 0.254), glow, H)
    orb((i * 0.432, -0.983, -0.074), (0.086, 0.05, 0.207), eye, H)
    for x, r, d, a in [
        (1.16, 0.415, 0.17, ink),
        (1.245, 0.356, 0.15, white),
        (1.321, 0.278, 0.08, violet),
        (1.36, 0.196, 0.035, glow),
        (1.388, 0.155, 0.036, ink),
    ]:
        cyl((i * x, 0, -0.05), r, d, a, H, (0, m.pi / 2, 0))
    orb(
        (i * 0.97, -0.07, -0.15), (0.25, 0.337, 0.518), white, T, (0.08, -i * 0.38, 0.1)
    )
    orb(
        (i * 0.97, -0.071, -0.147),
        (0.253, 0.338, 0.04),
        shell,
        T,
        (0.08, -i * 0.38, 0.1),
    )
    cyl((i * 0.64, -0.01, 0.105), 0.205, 0.32, ink, T, (0, m.pi / 2, 0))
# antenna
cyl((0.53, 0.04, 0.838), 0.115, 0.16, ink, H)
cyl((0.53, 0.04, 1.029), 0.039, 0.36, shell, H)
orb((0.53, 0.04, 1.217), (0.115,) * 3, glow, H)
cyl((0, 0, 0.45), 0.417, 0.325, ink, T)
orb((0, 0, -0.016), (0.679, 0.56, 0.687), white, T)
cyl((0, 0, -0.555), 0.392, 0.15, ink, T)
cyl((0, 0, -0.64), 0.302, 0.077, glow, T)
cyl((0, -0.536, 0.018), 0.182, 0.057, ink, T, (m.pi / 2, 0, 0))
cyl((0, -0.57, 0.018), 0.116, 0.04, glow, T, (m.pi / 2, 0, 0))
cyl((0, -0.596, 0.018), 0.068, 0.025, white, T, (m.pi / 2, 0, 0))


def area(loc, power, c, sz):
    b.ops.object.light_add(type="AREA", location=loc)
    o = b.context.object
    o.data.energy = power
    o.data.color = c
    o.data.shape = "DISK"
    o.data.size = sz
    o.rotation_euler = (
        (Vector((0, 0, 0)) - o.location).to_track_quat("-Z", "Y").to_euler()
    )


area((-3, -4, 5), 500, (0.92, 0.95, 1), 4)
area((4, 1, 2), 650, (0.25, 0.11, 1), 3.5)
area((0.7, 2, 3.3), 770, (0.32, 0.77, 1), 2.5)
area((-3, 0, -3), 350, (0.42, 0.12, 1), 2.2)
area((0, -1, -3), 100, (0.1, 0.8, 1), 1.2)
b.ops.object.camera_add(location=(2.8, -12, 1.82))
o = b.context.object
s.camera = o
o.data.type = "ORTHO"
o.data.ortho_scale = 3.8
o.rotation_euler = (
    (Vector((0, 0, 0.16)) - o.location).to_track_quat("-Z", "Y").to_euler()
)
s.render.filepath = os.path.join(os.getcwd(), "art/agent.png")
b.ops.render.render(write_still=True)
