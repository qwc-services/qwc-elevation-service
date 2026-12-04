import json
import math
import os
import re
import struct
from itertools import accumulate

from flask import Flask, abort, g, jsonify, make_response, request
from flask_restx import Resource, fields, reqparse
from osgeo import gdal, osr
from qwc_services_core.api import Api, CaseInsensitiveArgument
from qwc_services_core.runtime_config import RuntimeConfig
from qwc_services_core.tenant_handler import TenantHandler, TenantPrefixMiddleware, TenantSessionInterface

app = Flask(__name__)
api = Api(app, version='1.0', title='Elevation API',
          description="""API for Elevation service.""",
          default_label='Elevation operations', doc='/api/')

tenant_handler = TenantHandler(app.logger)
app.wsgi_app = TenantPrefixMiddleware(app.wsgi_app)
app.session_interface = TenantSessionInterface()


def get_datasets(tenant):
    if 'datasets' not in g:
        g.datasets = {}
    if tenant not in g.datasets:
        datasets = load_datasets(tenant)
        g.datasets[tenant] = datasets
    return g.datasets[tenant]


def load_single_dataset(dataset_filename):
    raster = gdal.Open(dataset_filename)
    if not raster:
        abort(make_response('Failed to open dataset', 500))

    gtrans = raster.GetGeoTransform()
    if not gtrans:
        abort(make_response('Failed to read dataset geotransform', 500))

    rasterSpatialRef = osr.SpatialReference()
    if rasterSpatialRef.ImportFromWkt(raster.GetProjectionRef()) != 0:
        abort(make_response('Failed to parse dataset projection', 500))

    band = raster.GetRasterBand(1)
    if not band:
        abort(make_response('Failed to open dataset raster band', 500))

    rasterUnitsToMeters = 1
    if band.GetUnitType() == "ft":
        rasterUnitsToMeters = 0.3048

    noDataValue = band.GetNoDataValue()
    if not noDataValue:
      noDataValue = None

    dataset = {
        "raster": raster,
        "band": band,
        "spatialRef": rasterSpatialRef,
        "geoTransform": gtrans,
        "unitsToMeters": rasterUnitsToMeters,
        "noDataValue": noDataValue
    }
    return dataset


def load_datasets(tenant):
    config_handler = RuntimeConfig("elevation", app.logger, 'qwc-elevation-service.json')
    config = config_handler.tenant_config(tenant)

    single_dataset = config.get('elevation_dataset')
    datasets_config = config.get('elevation_datasets')

    if (
        (not datasets_config or not isinstance(datasets_config, list) or len(datasets_config) == 0)
        and not single_dataset
    ):
        abort(make_response('elevation_datasets and elevation_dataset config parameters are undefined', 500))

    if single_dataset:
        datasets_config.insert(0, {
            "name": None,
            "dataset_path": single_dataset
        })

    datasets = [
        (
            cfg.get("name", None),
            load_single_dataset(cfg["dataset_path"])
        )
        for cfg in datasets_config
    ]
    return datasets


def sample_elevation(dataset, pos, crsTransform):
    gtrans = dataset["geoTransform"]

    pRaster = crsTransform.TransformPoint(pos[0], pos[1])

    # Geographic coordinates to pixel coordinates
    col = (
        -gtrans[0] * gtrans[5] + gtrans[2] * gtrans[3] - gtrans[2] * pRaster[1] + gtrans[5] * pRaster[0]
    ) / (
        gtrans[1] * gtrans[5] - gtrans[2] * gtrans[4]
    )
    row = (
        -gtrans[0] * gtrans[4] + gtrans[1] * gtrans[3] - gtrans[1] * pRaster[1] + gtrans[4] * pRaster[0]
    ) / (
        gtrans[2] * gtrans[4] - gtrans[1] * gtrans[5]
    )

    if (
        math.floor(col) > 0 and math.floor(col) < dataset["raster"].RasterXSize - 1 and
        math.floor(row) > 0 and math.floor(row) < dataset["raster"].RasterYSize - 1
    ):
        data = dataset["band"].ReadRaster(math.floor(col), math.floor(row), 2, 2, 2, 2, gdal.GDT_Float64)
    else:
        data = None

    if not data or len(data) != 32:
        return 0
    else:
        vals = struct.unpack('d' * 4, data)
        kRow = row - math.floor(row)
        kCol = col - math.floor(col)
        value = (vals[0] * (1. - kCol) + vals[1] * kCol) * (1. - kRow) + (vals[2] * (1. - kCol) + vals[3] * kCol) * (kRow)

        if value != dataset["noDataValue"]:
            return value * dataset["unitsToMeters"]
        else:
            return 0


getelevation_parser = reqparse.RequestParser(argument_class=CaseInsensitiveArgument)
getelevation_parser.add_argument(
    'pos', required=True, type=str,
    help="The position, as a  `x,y` string"
)
getelevation_parser.add_argument(
    'crs', required=True,
    help="The CRS of the position, as `EPSG:<srid>`"
)

@api.route('/getelevation')
class GetElevation(Resource):
    @api.doc('getelevation')
    @api.expect(getelevation_parser)
    @api.response(200, """Returns the elevation, in meters, as follows:
- `{ "elevation": <float> }` when a single dataset is configured
- `{ "elevation_list": [ { "dataset": <string>, "elevation": <float> }, ... ] }` if multiple datasets are configured
""")
    def get(self):
        """ Query the elevation at a specified position """
        args = getelevation_parser.parse_args()
        datasets = get_datasets(tenant_handler.tenant())
        try:
            pos = args['pos'].split(',')
            pos = [float(pos[0]), float(pos[1])]
        except Exception:
            return {"error": "Invalid position specified"}, 400
        try:
            epsg = int(re.match(r'epsg:(\d+)', args['crs'], re.IGNORECASE).group(1))
        except Exception:
            return {"error": "Invalid projection specified"}, 400

        inputSpatialRef = osr.SpatialReference()
        if inputSpatialRef.ImportFromEPSG(epsg) != 0:
            return {"error": "Failed to parse projection"}, 400


        elevations = []
        for (name, dataset) in datasets:
            crsTransform = osr.CoordinateTransformation(inputSpatialRef, dataset["spatialRef"])
            elevation = sample_elevation(dataset, pos, crsTransform)

            elevations.append({
                "dataset": name,
                "elevation": elevation
            })

        # Backwards compatibility for single dataset
        if len(elevations) == 1 and elevations[0]["dataset"] is None:
            return {"elevation": elevations[0]["elevation"]}
        return {"elevation_list": elevations}


getheightprofile_model = api.model('Height profile query', {
    'coordinates': fields.List(
        fields.List(fields.Float), required=True,
        description="List of coordinates as `[[x1, y1], [x2, y2], ...]`",
        example='[[x1, y1], [x2, y2], ...]'
    ),
    'distances': fields.List(
        fields.Float, required=True,
        description="List of distances between coordinates, as `[<dist_x1_x2>, <dist_x2_x3>, ...]`",
        example='[<dist_x1_x2>, <dist_x2_x3>, ...]'
    ),
    'projection': fields.String(required=True, description="CRS of coordinates, as `EPSG:<srid>`", example='EPSG:<srid>'),
    'samples': fields.Integer(required=True, description="Number of height samples to return", min=2, example='50')
})

@api.route("/getheightprofile")
class GetHeightProfile(Resource):
    @api.doc('getheightprofile')
    @api.expect(getheightprofile_model)
    @api.response(
        200,
        'Returns elevations, in meters, as follows:\n' +
        '- Signle dataset: `{"elevations": [<float>, <float>, ...]}`\n' +
        '- Multiple datasets: `{"elevation_list": [{"dataset": <string>, "elevations": [<float>, <float>, ...]}, ...]}`'
    )
    def post(self):
        """ Query elevations for a list of coordinates """
        datasets = get_datasets(tenant_handler.tenant())
        data = api.payload

        if len(data["coordinates"]) < 2:
            return {"error": "Insufficient number of coordinates specified"}, 400

        if len(data["distances"]) != len(data["coordinates"]) - 1:
            return {"error": "Invalid number of distances specified"}, 400

        try:
            epsg = int(re.match(r'epsg:(\d+)', data["projection"], re.IGNORECASE).group(1))
        except Exception:
            return {"error": "Invalid projection specified"}, 400

        try:
            numSamples = int(data["samples"])
        except Exception:
            return {"error": "Invalid sample count specified"}, 400

        inputSpatialRef = osr.SpatialReference()
        if inputSpatialRef.ImportFromEPSG(epsg) != 0:
            return {"error": "Failed to parse projection"}, 400

        datasets_elevations = []

        for (name, dataset) in datasets:
            crsTransform = osr.CoordinateTransformation(inputSpatialRef, dataset["spatialRef"])

            elevations = []

            x = 0
            i = 0
            p1 = data["coordinates"][i]
            p2 = data["coordinates"][i + 1]
            dr = (p2[0] - p1[0], p2[1] - p1[1])
            cumDistances = list(accumulate(data["distances"]))
            cumDistances.insert(0, 0)
            totDistance = sum(data["distances"])
            for _s in range(numSamples):
                while i + 2 < len(cumDistances) and x > cumDistances[i + 1]:
                    i += 1
                    p1 = data["coordinates"][i]
                    p2 = data["coordinates"][i + 1]
                    dr = (p2[0] - p1[0], p2[1] - p1[1])

                try:
                    mu = (x - cumDistances[i]) / (cumDistances[i+1] - cumDistances[i])
                except ZeroDivisionError:
                    mu = 0

                pos = (p1[0] + mu * dr[0], p1[1] + mu * dr[1])

                elevation = sample_elevation(dataset, pos, crsTransform)
                elevations.append(elevation)

                x += totDistance / (numSamples - 1)

            datasets_elevations.append({
                "dataset": name,
                "elevations": elevations
            })

        # Backwards compatibility for single dataset
        if len(datasets_elevations) == 1 and datasets_elevations[0]["dataset"] is None:
            return {"elevations": datasets_elevations[0]["elevations"]}

        return {"elevations_list": datasets_elevations}

""" service info endpoint """
@api.route("/service_info")
class ServiceInfo(Resource):
    def get(self):
        return jsonify({
            "name": "elevation"
        })

""" schema endpoint """
@api.route("/schema.json")
class ConfigSchema(Resource):
    def get(self):
        with open(RuntimeConfig.schema_path('qwc-elevation-service.json')) as fh:
            return jsonify(json.load(fh))

""" config validation endpoint """
@api.route("/validate_config")
class ValidateConfig(Resource):
    @api.expect((fields.Raw(), "JSON service config"))
    def post(self):
        handler = RuntimeConfig("elevation", app.logger, 'qwc-elevation-service.json')
        config = request.get_json()
        if config is None:
            return jsonify({"errors": "Invalid or missing JSON payload"}), 400

        return jsonify(handler.validate(config))

""" readyness probe endpoint """
@app.route("/ready", methods=['GET'])
def ready():
    return {"status": "OK"}


""" liveness probe endpoint """
@app.route("/healthz", methods=['GET'])
def healthz():
    dataset = get_datasets(tenant_handler.tenant())
    if dataset is None:
        return {"status": "FAIL", "cause": "Failed to open elevation_dataset"}, 500

    return {"status": "OK"}


if __name__ == "__main__":
    from flask_cors import CORS
    CORS(app)
    app.run(host='localhost', port=os.environ.get("FLASK_RUN_PORT", 5000), debug=True)
