import sys, pathlib
sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))
import types

def test_import_pipeline():
    import src.pipeline.pipeline as pipeline
    assert isinstance(pipeline.run_pipeline, types.FunctionType)
