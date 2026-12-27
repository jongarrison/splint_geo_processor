import json


def write_worn_reference(path, mesh, fixture_name, centerline, angle=None):
    def coords(point):
        return [point.X, point.Y, point.Z]

    path.write_text(json.dumps({
        "fixture": fixture_name,
        "units": "mm",
        "angle": angle,
        "centerline": [coords(point) for point in centerline],
        "vertices": [coords(point) for point in mesh.Vertices],
        "faces": [[face.A, face.B, face.C] if face.IsTriangle
                  else [face.A, face.B, face.C, face.D] for face in mesh.Faces],
    }), encoding="utf-8")
