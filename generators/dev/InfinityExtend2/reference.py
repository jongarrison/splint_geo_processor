"""Solve isolated native GH alignment/cutter fragments with supplied geometry and no job IO."""

from contextlib import contextmanager
import hashlib
import math
from pathlib import Path
import xml.etree.ElementTree as ET

SOURCE = Path(__file__).resolve().parents[2] / "InfinityExtend.gh"
TARGETS = {
    "material_shell_brep": ("6b207d4a-41bb-456f-b13f-429ee17305b2", 0),
    "first_orientation_shift_transform": ("6b207d4a-41bb-456f-b13f-429ee17305b2", 1),
    "first_segment_line": ("2fd2fce9-058d-4b6c-ba74-5d17107b230a", 0),
    "second_segment_line": ("09912856-ede1-4729-82f4-b4d82395251a", 0),
    "outer_shell_brep": ("6c99af4a-300f-4718-9806-c085c618bfcc", 0),
    "inner_shell_brep": ("ed70fac7-4ce5-4372-9c9d-8103cc6c4899", 0),
    "joint_centroid": ("eb6d13fc-0884-48b0-83bc-7e169b0e4421", 0),
}


@contextmanager
def native_upper_cone_reference():
    """Solve the original single-member cone cluster without its series transpose or any Python nodes."""
    import clr
    clr.AddReference("Grasshopper")
    import Grasshopper
    from GH_IO.Serialization import GH_Archive
    from Grasshopper.Kernel.Data import GH_Path
    from Grasshopper.Kernel.Types import GH_Point
    from System import Guid

    original_hash = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    previous = Grasshopper.Kernel.GH_Document.EnableSolutions
    Grasshopper.Kernel.GH_Document.EnableSolutions = False
    document = Grasshopper.Kernel.GH_Document()
    try:
        archive = GH_Archive()
        if not archive.ReadFromFile(str(SOURCE)) or not archive.ExtractObject(document, "Definition"):
            raise RuntimeError("Cannot extract original upper comfort cone.")
        for component in document.Objects:
            if hasattr(component, "Locked"):
                component.Locked = True
        cluster = document.FindObject(Guid("df8e63e7-2fc4-4762-a5b3-324feeb3b985"), False)
        inner = cluster.Document("")
        loft = inner.FindObject(Guid("866f9554-ce92-4b29-b297-0a6a2fc9644c"), False)
        loft.Params.Input[0].RemoveAllSources()
        for identifier in ("69a59eef-37c6-4a71-bf6c-59e99c4b1dc1", "31c70f4e-8732-4621-a20e-ddd26e2256c8"):
            circle = inner.FindObject(Guid(identifier), False)
            loft.Params.Input[0].AddSource(circle.Params.Output[0])
        inputs = [inner.FindObject(Guid(identifier), False) for identifier in (
            "bfa7679d-2bfc-48d5-b3c6-da0b5d5457c1", "10c64f8c-c8bb-4963-b829-00d9d813d1cb",
            "48104feb-5fc9-4b09-bb6e-c08590c4835d", "a9642abd-57d8-4a99-85eb-faff7430cc9c",
            "22ee9151-8fee-4ca4-958e-b47254825b9a",
        )]
        for parameter in inputs:
            parameter.RemoveAllSources()
        target = inner.FindObject(Guid("b58e767b-8632-4a1d-a039-d3b3e47639fa"), False)
        allowed = {"Point", "Line", "Curve", "Extend Curve", "Vector", "Vector 2Pt", "Unit Vector", "Amplitude", "Move",
                   "Number", "Panel", "Circle 3Pt", "Loft", "Loft Options", "Cap Holes", "Cluster",
                   "End Points", "Length", "Addition", "Subtraction", "Negative", "Multiplication"}

        def restrict(owner, outputs):
            """Validate and unlock only native ancestors, recursively inspecting nested extension clusters."""
            ancestors = {}

            def visit(component):
                identifier = str(component.InstanceGuid)
                if identifier in ancestors:
                    return
                ancestors[identifier] = component
                if component.Name not in allowed:
                    raise RuntimeError("Unexpected cone reference dependency: " + component.Name)
                parameters = list(component.Params.Input) if hasattr(component, "Params") else [component]
                for parameter in parameters:
                    if hasattr(parameter, "Sources"):
                        for source in parameter.Sources:
                            visit(source.Attributes.GetTopLevel.DocObject)
                if component.Name == "Cluster":
                    child = component.Document("")
                    hooks = [item for item in child.Objects if "ClusterOutput" in item.GetType().Name]
                    if not hooks:
                        raise RuntimeError("Cannot locate nested cone extension output hooks.")
                    restrict(child, hooks)

            for output in outputs:
                visit(output)
            for component in owner.Objects:
                if hasattr(component, "Locked"):
                    component.Locked = str(component.InstanceGuid) not in ancestors

        allowed.update({"Cluster Input", "Cluster Output"})
        restrict(inner, [target])

        def solve(center, points, *, debug=None):
            """Evaluate the saved +/-5 mm extension, circle, normal loft and cap operations for one cone."""
            for parameter, point in zip(inputs, [center, center] + list(points)):
                parameter.PersistentData.Clear()
                parameter.PersistentData.Append(GH_Point(point), GH_Path(0))
                parameter.ExpireSolution(False)
            Grasshopper.Kernel.GH_Document.EnableSolutions = True
            inner.Enabled = True
            inner.NewSolution(False)
            if debug is not None:
                debug["section_circles"] = [value.ScriptVariable()
                                            for value in loft.Params.Input[0].VolatileData.AllData(True)]
                debug["loft_options"] = [value.ScriptVariable()
                                         for value in loft.Params.Input[1].VolatileData.AllData(True)]
                for name, identifier in (("far_points", "69a59eef-37c6-4a71-bf6c-59e99c4b1dc1"),
                                         ("near_points", "31c70f4e-8732-4621-a20e-ddd26e2256c8")):
                    circle = inner.FindObject(Guid(identifier), False)
                    debug[name] = [[value.ScriptVariable() for value in parameter.VolatileData.AllData(True)]
                                   for parameter in circle.Params.Input]
            values = list(target.Params.Output[0].VolatileData.AllData(True))
            if len(values) != 1:
                raise RuntimeError("Original cone did not produce exactly one solid.")
            solid = values[0].ScriptVariable()
            if not solid.IsValid or not solid.IsSolid or not solid.IsManifold:
                raise RuntimeError("Original cone reference is not a closed manifold solid.")
            return solid

        yield solve
    finally:
        document.Dispose()
        Grasshopper.Kernel.GH_Document.EnableSolutions = previous
        if hashlib.sha256(SOURCE.read_bytes()).hexdigest() != original_hash:
            raise RuntimeError("Original GH changed during upper cone comparison.")


@contextmanager
def native_alignment_reference(*, include_body=False):
    """Detach geometry inputs and lock everything outside the selected native-only fragment."""
    import clr
    clr.AddReference("Grasshopper")
    import Grasshopper
    from GH_IO.Serialization import GH_Archive
    from Grasshopper.Kernel.Data import GH_Path
    from Grasshopper.Kernel.Types import GH_Brep, GH_Curve
    from System import Guid

    original_hash = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    previous = Grasshopper.Kernel.GH_Document.EnableSolutions
    Grasshopper.Kernel.GH_Document.EnableSolutions = False
    document = Grasshopper.Kernel.GH_Document()
    try:
        archive = GH_Archive()
        if not archive.ReadFromFile(str(SOURCE)):
            raise RuntimeError("Cannot read InfinityExtend reference graph.")
        tree = ET.fromstring(archive.Serialize_Xml())
        streaming = set()
        for container in tree.findall(".//chunk[@name='Object']/chunks/chunk[@name='Container']"):
            stream = container.find("items/item[@name='Stream']")
            identifier = container.find("items/item[@name='InstanceGuid']")
            if stream is not None and stream.text == "true" and identifier is not None:
                streaming.add(identifier.text)
        if not archive.ExtractObject(document, "Definition"):
            raise RuntimeError("Cannot extract InfinityExtend reference graph.")
        document.FilePath = str(SOURCE)
        boundaries = {
            "outer_shell_brep": ("47b6d795-6218-4f76-9ad3-73557fb37242", GH_Brep),
            "material_shell_brep": ("4eea014f-4342-403d-baf3-df865f481586", GH_Brep),
            "inner_shell_brep": ("881f3eea-b508-4e13-8149-97d185a165aa", GH_Brep),
            "splint_centerline": ("438f6fa7-7b76-41f6-a51f-af0817e7238e", GH_Curve),
            "shell_components": ("45f4d2ce-b4d8-4469-8059-282735335232", GH_Brep),
        }
        specifications = dict(TARGETS)
        if include_body:
            boundaries.update({
                "center_band": ("06882190-e31e-4442-afe1-f27bbb77cf0d", GH_Curve),
                "root_band": ("8f15e7fe-030c-4718-ba36-cbec46a0888c", GH_Curve),
                "tip_band": ("f019098b-9546-4984-99a3-4f0b2b92707c", GH_Curve),
            })
            specifications.update({
                "cutter_curve": ("d50ec19a-debf-4d7c-ab2f-c8e833920623", 0),
                "side_cutter_volume": ("4d360c34-f4b4-488c-ae78-0c93d5fcd442", 0),
                "splint_body": ("c3dbd9db-20fb-4738-8e51-f3b4bd7ef7ac", 0),
            })
            join = document.FindObject(Guid("f3de3f6f-d37e-47fc-9d90-f8c41148dbbe"), False)
            if join is None:
                raise RuntimeError("Missing native profile Join Curves node.")
            join.Params.Input[0].RemoveAllSources()
            for identifier in (
                "b79b3f54-26b1-4634-94d1-ee581978488e", "b00f4a91-537e-4c9d-af59-484a6de0564a",
                "35566471-42c4-49da-99d2-c8cf0d66c8cb", "c2958c08-e674-4003-b1cb-bcedcf41270d",
                "f065e2cc-73c6-4cb8-9560-abf8b6e450b6", "4c3035b5-1092-4d31-b4d0-4ef2ff6f3334",
                "fd1dc505-f08a-4da1-a11d-fc8071ca917d",
            ):
                line = document.FindObject(Guid(identifier), False)
                if line is None:
                    raise RuntimeError("Missing native outline segment: " + identifier)
                join.Params.Input[0].AddSource(line.Params.Output[0])
        inputs = {}
        for key, (identifier, wrapper) in boundaries.items():
            parameter = document.FindObject(Guid(identifier), False)
            if parameter is None:
                raise RuntimeError("Missing reference input: " + key)
            parameter.RemoveAllSources()
            parameter.PersistentData.Clear()
            inputs[key] = (parameter, wrapper)
        ancestors = {}

        def visit(component):
            """Restrict solving to the exact transitive dependencies of requested outputs."""
            identifier = str(component.InstanceGuid)
            if identifier in ancestors:
                return
            ancestors[identifier] = component
            parameters = list(component.Params.Input) if hasattr(component, "Params") else [component]
            for parameter in parameters:
                if hasattr(parameter, "Sources"):
                    for source in parameter.Sources:
                        visit(source.Attributes.GetTopLevel.DocObject)

        targets = {}
        for key, (identifier, output_index) in specifications.items():
            component = document.FindObject(Guid(identifier), False)
            if component is None:
                raise RuntimeError("Missing reference output: " + key)
            visit(component)
            targets[key] = component.Params.Output[output_index]
        allowed = {"Curve", "Brep", "Geometry", "Explode", "List Item", "End Points", "Unit Vector",
                   "Line", "Point", "Vector", "Number", "Integer", "XZ Plane", "Angle", "Rotate",
                   "Relay", "Transform", "Volume"}
        if include_body:
            allowed.update({"Midpoint", "Move", "Multiplication", "Negative", "Unit Z", "Unit Y",
                            "Join Curves", "Connect Curves", "Project", "Boundary Surfaces", "Extrude",
                            "Solid Intersection", "Number Slider"})
        for component in ancestors.values():
            if str(component.InstanceGuid) in streaming:
                raise RuntimeError("Streaming output panel is not permitted in the reference.")
            if component.Name == "Panel":
                if component.SourceCount == 0 and not math.isfinite(float(component.UserText)):
                    raise RuntimeError("Expected a finite numeric constant panel.")
                continue
            if component.Name not in allowed:
                raise RuntimeError("Unexpected reference dependency: " + component.Name)
        for component in document.Objects:
            if hasattr(component, "Locked"):
                component.Locked = str(component.InstanceGuid) not in ancestors

        def solve(preform, bands=None):
            """Run native construction nodes for one angle, bypassing only series-transpose wiring."""
            for key, (parameter, wrapper) in inputs.items():
                parameter.PersistentData.Clear()
                source = bands if key in ("center_band", "root_band", "tip_band") else preform
                value = getattr(source, key)
                values = value if key == "shell_components" else [value]
                for geometry in values:
                    parameter.PersistentData.Append(wrapper(geometry.Duplicate()), GH_Path(0))
                parameter.ExpireSolution(False)
            Grasshopper.Kernel.GH_Document.EnableSolutions = True
            document.Enabled = True
            document.NewSolution(False)
            errors = []
            for component in ancestors.values():
                if hasattr(component, "RuntimeMessages"):
                    for message in component.RuntimeMessages(Grasshopper.Kernel.GH_RuntimeMessageLevel.Error):
                        errors.append(component.NickName + ": " + str(message))
            if errors:
                raise RuntimeError("Native reference errors: " + "; ".join(errors))
            result = {}
            for key, parameter in targets.items():
                values = list(parameter.VolatileData.AllData(True))
                if len(values) != 1:
                    raise RuntimeError("Expected one reference value for {0}, got {1}".format(key, len(values)))
                result[key] = values[0].ScriptVariable()
            return result

        yield solve
    finally:
        document.Dispose()
        Grasshopper.Kernel.GH_Document.EnableSolutions = previous
        if hashlib.sha256(SOURCE.read_bytes()).hexdigest() != original_hash:
            raise RuntimeError("Reference GH changed during comparison.")