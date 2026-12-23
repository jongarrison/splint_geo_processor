import os
import sys
import json
import time
from pathlib import Path
import traceback
import rhinoscriptsyntax as rs
import shutil
from Rhino.Geometry import Brep
import Rhino.Geometry as rg
import scriptcontext as sc

splint_home_dir = Path("~/SplintFactoryFiles/").expanduser()
Path(splint_home_dir).mkdir(parents=True, exist_ok=True)
splint_inbox_dir = os.path.join(splint_home_dir, "inbox")
Path(splint_inbox_dir).mkdir(parents=True, exist_ok=True)
splint_outbox_dir = os.path.join(splint_home_dir, "outbox")
Path(splint_outbox_dir).mkdir(parents=True, exist_ok=True)
splint_archive_dir = os.path.join(splint_home_dir, "archive")
Path(splint_archive_dir).mkdir(parents=True, exist_ok=True)

def inclusionTest():
    log("You got it!")


_STICKY_START_TIME_KEY = "SF_GENERATION_START_TIME"

def mark_generation_start():
    """Record the generation start time in sc.sticky for later elapsed time calculation.
    Call this early in your Grasshopper script, before geometry generation begins."""
    sc.sticky[_STICKY_START_TIME_KEY] = time.time()
    log("mark_generation_start: recorded start time")

def get_generation_elapsed():
    """Return elapsed seconds since mark_generation_start() was called, or None if not set."""
    start = sc.sticky.get(_STICKY_START_TIME_KEY)
    if start is None:
        return None
    return time.time() - start

def get_output_mesh_filename(jobname, extension):
    return os.path.join(splint_outbox_dir, f"{jobname}.{extension}") #extension is probably obj

def get_inbox_job_filepath(jobname):
    return os.path.join(splint_inbox_dir, f"{jobname}.json")

def get_outbox_job_confirmation_filepath(jobname):
    return os.path.join(splint_outbox_dir, f"{jobname}.json")

def get_log_filepath():
    context = sc.sticky.get("SF_RHINO_RUN_CONTEXT")
    if context:
        return context["log_path"]
    return os.path.join(splint_outbox_dir, "log.txt")

def get_generator_filepath():
    return Path(__file__).parent.parent.resolve()

_log_t0 = time.time()

def log(message):
    elapsed = time.time() - _log_t0
    print("[{:.1f}s] log:{}".format(elapsed, message))
    sys.stdout.flush()
    if sc.sticky.get("SF_RHINO_RUN_CONTEXT"):
        return
    with open(get_log_filepath(), "a", encoding='utf-8') as f:
        f.write("{}\n".format(message))

def log_clear(message=""):
    print(f"log_clear:{message}")
    with open(get_log_filepath(), "a", encoding='utf-8') as f:
        f.write(f"\n\n============================================")
        f.write(f"{message}\n")

log(f"Splint Home Dirs verified: {splint_home_dir=}")


# -- GH Python data transit utilities --
# Python objects passing through GH wires get wrapped in GH_ObjectWrapper.
# Use gh_encode on output when you need reliable object round-tripping
# (especially dicts), and gh_decode on input to unwrap.

def _gh_unwrap_item(item):
    """Unwrap a single item from its GH wrapper if needed."""
    try:
        from Grasshopper.Kernel.Types import GH_ObjectWrapper
        if isinstance(item, GH_ObjectWrapper):
            return item.Value
    except ImportError:
        pass

    # Most GH goo types expose ScriptVariable() and/or Value.
    script_variable = getattr(item, "ScriptVariable", None)
    if callable(script_variable):
        try:
            return script_variable()
        except Exception:
            pass

    if hasattr(item, "Value"):
        try:
            return item.Value
        except Exception:
            pass

    return item

def gh_encode(data):
    """Encode Python data for GH output.

    Wraps data in GH_ObjectWrapper so GH does not auto-iterate dict keys.
    For list/tuple outputs, wraps each item.
    """
    try:
        from Grasshopper.Kernel.Types import GH_ObjectWrapper
    except ImportError:
        return data

    if isinstance(data, (list, tuple)):
        return [GH_ObjectWrapper(item) for item in data]
    return GH_ObjectWrapper(data)


def gh_decode(data, as_list=True):
    """Decode GH input to Python objects.

    Handles all common GH input shapes:
      - Single item (Item Access): decodes to [unwrapped_item]
      - List of items (List Access, possibly flattened tree): returns [unwrapped, ...]
      - Already a plain Python list/tuple: unwraps each element

    Args:
      data: GH input value.
      as_list: When True (default), always return a list.
               When False, return the single item for 1-item input.
    """
    if isinstance(data, (list, tuple)):
        decoded = [_gh_unwrap_item(item) for item in data]
    else:
        decoded = [_gh_unwrap_item(data)]

    if as_list:
        return decoded
    return decoded[0] if len(decoded) == 1 else decoded


def gh_decode_one(data):
    """Decode GH input and prefer a scalar return for single-item input."""
    return gh_decode(data, as_list=False)

def confirm_job_is_processed_and_exit(jobname, is_success, message):
    job_path = Path(get_inbox_job_filepath(jobname))

    conf_path = Path(get_outbox_job_confirmation_filepath(jobname))
    try:
        # IMPORTANT: These [PIPELINE_RESULT:...] markers are parsed by
        # splint_geo_processor/src/processors/pipeline.ts to detect job
        # completion. Do not change the format without updating the poller.
        if is_success:
            log(f"[PIPELINE_RESULT:SUCCESS] {message=} {jobname=}")
        else:
            log(f"[PIPELINE_RESULT:FAILURE] {message=} {jobname=}")

    except Exception as e:
        conf_data = {"result": "FAILURE", "phase": "during confirmation", "exception": f"{traceback.format_exc()}", "message": message}
        with open(conf_path, "w", encoding='utf-8') as f:
            json.dump(conf_data, f, indent=2)        

def load_oldest_json_job_file(directory, algorithm_name):
    """
    List all JSON files in the specified directory and process the oldest one.
    
    Args:
        directory_path (str): Path to the directory containing JSON files
    
    Returns:
        dict: Contents of the oldest JSON file, or None if no files found
    """
    # Check if directory exists
    directory = Path(directory)

    if not directory.exists():
        log(f"Directory {directory} does not exist.")
        return None
    
    # Find all JSON files in the directory
    json_files = list(directory.glob(f"{algorithm_name}*.json"))
    
    log(f"{json_files=}")

    if not json_files:
        log(f"No JSON files found in {directory}")
        return None
    
    log(f"Found {len(json_files)} JSON file(s):")
    for file in json_files:
        log(f"  - {file.name}")
    
    # Find the oldest file by creation time
    oldest_file = min(json_files, key=lambda f: f.stat().st_ctime)
    
    log(f"\nProcessing oldest file: {oldest_file.name}")
    
    try:
        # Read and parse the JSON file
        with open(oldest_file, 'r', encoding='utf-8') as file:
            raw_data = file.read()
            data = json.loads(raw_data)
        
        data["jobname"] = oldest_file.stem #name
        log("Successfully loaded JSON data.")
        return data, raw_data
    
    except json.JSONDecodeError as e:
        log(f"Error parsing JSON file {oldest_file.name}: {e}")
        return None
    except Exception as e:
        log(f"Error reading file {oldest_file.name}: {e}")
        return None

def extract_server_params_data(json_data):
    result_data = None

    if json_data is not None:
        log("\nJSON data loaded successfully:")
        log(f"Data type: {type(json_data)}")
        
        for key in list(json_data.keys()):
            log(f"INPUT: {key}: {json_data[key]}")

        result_data = json.loads(json_data["params"]) if "params" in json_data else None

        if result_data is None:
            log("No 'params' key found in JSON data.")
        else:
            result_data["jobname"] = json_data["jobname"]
            result_data["objectId"] = json_data.get("metadata", {}).get("objectId", "NA")

            for key in list(result_data.keys()):
                log(f"RESULT: {key}: {result_data[key]}")
            return result_data
    raise Exception("No data found to extract correctly")

def get_next_geo_job(algorithm_name):
    try:
        log(f"get_next_geo_job {algorithm_name=}")
        result = load_oldest_json_job_file(splint_inbox_dir, algorithm_name)

        if result is None:
            log(f"No job file found for '{algorithm_name}' in {splint_inbox_dir}")
            return None

        json_data, raw_data = result
        return extract_server_params_data(json_data), raw_data
    except Exception as e:
        log(f"Exception in get_next_geo_job: {traceback.format_exc()}")
        return None

def load_dev_data(geo_algorithm_name):
    dev_data_path = Path.joinpath(get_generator_filepath(), f"{geo_algorithm_name}.json")
    raw_data = None

    log(f"Loading dev data from {dev_data_path}")
    if not dev_data_path.exists():
        log(f"Dev data file does not exist: {dev_data_path}")
        raise Exception(f"Dev data file does not exist: {dev_data_path}")

    try:
        with open(dev_data_path, 'r', encoding='utf-8') as file:
            raw_data = file.read()
            data = json.loads(raw_data)
            data["jobname"] = dev_data_path.stem #name

            log(f"Loaded dev data from {dev_data_path}")
            return extract_server_params_data(data), raw_data
    except json.JSONDecodeError as e:
        log(f"Error parsing dev data JSON file {dev_data_path}: {e}")
        raise e
    except Exception as e:
        log(f"Error reading dev data file {dev_data_path}: {e}")
        raise e



def load_job_data(is_production_mode, geo_algorithm_name):
    context = sc.sticky.get("SF_RHINO_RUN_CONTEXT", {})
    fixture_path = context.get("legacy_fixture_path")
    if fixture_path is not None:
        fixture = Path(fixture_path)
        raw_data = fixture.read_text(encoding="utf-8")
        data = json.loads(raw_data)
        if data.get("algorithm") != geo_algorithm_name:
            raise ValueError(f"Fixture {fixture.name} is not for {geo_algorithm_name}")
        data["jobname"] = fixture.stem
        job_data = extract_server_params_data(data)
        return job_data, job_data["objectId"], fixture.stem, context["outbox_dir"], raw_data

    jobname = "LocalDev"
    objectID = "NONE"
    job_data = None
    root_filename_out = None


    output_dir_out = splint_outbox_dir

    if not is_production_mode:
        log("DEV: Looking for available job data...")
        job_data, raw_data = load_dev_data(geo_algorithm_name)
        log(f"DEV: Received dev job_data={job_data}")

        jobname = job_data["jobname"]
        objectID = job_data.get("objectId", "LOCL")
        root_filename_out = f"DEV_{geo_algorithm_name}_{objectID}"
    else:
        # We start hunting for files to see if work needs to be done.
        log("PROD: Looking for available job data...")
        result = get_next_geo_job(geo_algorithm_name)
        log(f"PROD: get_next_geo_job returned: {type(result)}")

        if result is None:
            log("No Prod Job Data Available")
            raise Exception(f"PROD: No job file found in inbox for '{geo_algorithm_name}'. Is the inbox empty?")

        job_data, raw_data = result
        jobname = job_data["jobname"]
        objectID = job_data.get("objectId", "NA")
        root_filename_out = jobname

    return job_data, objectID, root_filename_out, output_dir_out, raw_data

def checkGeometryExists(geo):
    """
    Check if in various forms of geometry input, there is valid geometry present.
    geo could be a list or a single geometry item.
    could be a brep or something else
    """
    print(f"{geo=} type={type(geo)}")

    isExisting = False

    if geo is None:
        print("geo is None (root)")
        isExisting = False
    elif type(geo) is Brep:
        print("geo is Brep. Yay.")
        isExisting = True
    elif hasattr(geo, '__getitem__'):
        if len(geo) == 0 or geo[0] is None:
            print(f"geo[0] is None len={len(geo)}")
            isExisting = False
        else:
            isExisting = len(geo) == 1
            print(f"geo is list of {len(geo)} len. {isExisting=}")
    else:
        print("fall through no recognized type")

    doesExist = isExisting
    doesntExist = not isExisting
    print(f"{doesExist=} {doesntExist=}") #Sure this looks funny, but it's useful for debugging and keeping component code minimal
    return doesExist

def trim_solid_robust(brep_to_trim, cutting_brep, tolerance=None):
    """
    Robust brep trimming with fallbacks for tangent/overlapping surfaces.
    Returns open brep with naked edges (like GH TrimSolid component).
    """
    brep_to_trim = rs.coercebrep(brep_to_trim)
    cutting_brep = rs.coercebrep(cutting_brep)
    log(f"trim_solid_robust brep_to_trim={type(brep_to_trim)} cutting_brep={type(cutting_brep)} tolerance={tolerance}")
    if tolerance is None:
        log(f"{sc.doc.ModelAbsoluteTolerance=}")
        tolerance = sc.doc.ModelAbsoluteTolerance
    
    # Method 1: Try direct Split
    log("Method 1: Try direct Split")
    try:
        pieces = brep_to_trim.Split(cutting_brep, tolerance)
        log(f"trim_solid_robust 1 {pieces=}")
        if pieces and len(pieces) > 0:
            # Return the piece(s) - you may need logic to pick the right one
            return pieces
    except Exception as e:
        log(f"Exception in trim_solid_robust Method 1: {traceback.format_exc()}")
    
    # Method 2: Try with slightly larger tolerance
    log("Method 2: Try with slightly larger tolerance")
    try:
        pieces = brep_to_trim.Split(cutting_brep, tolerance * 10)
        #Can we find the piece with significant overlap with brep_to_trim?

        log(f"trim_solid_robust 2 {pieces=}")
        if pieces and len(pieces) > 0:
            return pieces
    except Exception as e:
        log(f"Exception in trim_solid_robust Method 2: {traceback.format_exc()}")
    
    # Method 3: Try intersecting first, then trim
    # (more robust for tangent surfaces)
    log("Method 3: Try intersecting first, then trim")
    try:
        # Get intersection curves
        intersection = rg.Intersect.Intersection.BrepBrep(
            brep_to_trim, cutting_brep, tolerance
        )
        log(f"trim_solid_robust 3 {intersection=}")

        if intersection[1]:  # if curves exist
            # Use curves to split
            # This is more complex - may need curve-based splitting
            pass
    except Exception as e:
        log(f"Exception in trim_solid_robust Method 3: {traceback.format_exc()}")

    
    # Return None or original brep if all methods fail
    return None