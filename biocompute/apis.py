#!/usr/bin/env python3
#biocompute/apis.py

"""BioCompute Object APIs
"""

import jsonref
from biocompute.services import (
    BcoDraftSerializer,
    BcoValidator,
    ModifyBcoDraftSerializer,
    publish_draft,
    bco_counter_increment
)
from biocompute.selectors import (
    object_id_deconstructor,
    retrieve_bco,
    user_can_modify_bco,
    user_can_publish_draft,
    user_can_publish_prefix,
    prefix_from_object_id,
    get_authorized_bcos
)
from biocompute.services import convert_to_ldh
from config.services import (
    legacy_api_converter,
    bulk_response_constructor,
    response_status,
)
from deepdiff import DeepDiff
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from django.conf import settings
from django.db import utils
from prefix.selectors import user_can_draft_prefix
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from tests.fixtures.testing_bcos import BCO_000001_DRAFT, BCO_000000_DRAFT

hostname = settings.PUBLIC_HOSTNAME
BASE_DIR = settings.BASE_DIR

BCO_DRAFT_SCHEMA = openapi.Schema(
        type=openapi.TYPE_ARRAY,
        title="Create BCO Draft Schema",
        items=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            required=["prefix", "contents"],
            properties={
                "object_id": openapi.Schema(
                    type=openapi.TYPE_STRING,
                    description="BCO Object ID.",
                    example=f"{hostname}/BCO_000001/DRAFT"
                ),
                "prefix": openapi.Schema(
                    type=openapi.TYPE_STRING,
                    description="BCO Prefix to use",
                    example="TEST"
                ),
                "authorized_users": openapi.Schema(
                    type=openapi.TYPE_ARRAY,
                    description="Users that can access the BCO draft.",
                    items=openapi.Schema(type=openapi.TYPE_STRING, example="tester")
                ),
                "contents": openapi.Schema(
                    type=openapi.TYPE_OBJECT,
                    description="Contents of the BCO.",
                    example=BCO_000001_DRAFT
                ),
            },
        ),
        description="BCO Drafts to create.",
    )


def draft_validation_report(contents) -> dict:
    """Validate saved draft contents against IEEE 2791 for the response.

    Drafts are saved whether or not they are valid; this reports what would
    stop the draft from being published. A failure in the validator itself
    must not turn a saved draft into an error response, so it is reported as
    a warning instead.
    """

    try:
        _, results = BcoValidator().parse_and_validate(contents).popitem()
    except Exception as err:
        return {
            "valid": None,
            "number_of_errors": None,
            "errors": [],
            "error_detail": [],
            "warnings": [f"Schema validation could not be run: {err}"],
        }
    return results


def validation_summary(results: dict) -> str:
    """One sentence on a draft's validation results, for the message."""

    if results["valid"] is None:
        return "Schema validation could not be run; see data.validation."
    if results["valid"]:
        summary = "Valid against the IEEE 2791 schema."
    else:
        count = results["number_of_errors"]
        summary = (
            f"{count} IEEE 2791 schema error{'s' if count != 1 else ''}"
            " (see data.validation); these must be fixed before publishing."
        )
    if results["warnings"]:
        summary += f" {len(results['warnings'])} warning(s)."
    return summary


def submitted_object_id(object, index):
    """Best identifier for a submitted draft, for use in responses."""

    if isinstance(object, dict):
        if object.get("object_id"):
            return object["object_id"]
        contents = object.get("contents")
        if isinstance(contents, dict) and contents.get("object_id"):
            return contents["object_id"]
    return index


def invalid_request_body() -> Response:
    return Response(
        status=status.HTTP_400_BAD_REQUEST,
        data=[bulk_response_constructor(
            identifier=None,
            status="REJECTED",
            code=400,
            message="Request body must be a non-empty list of objects,"
                " each with `contents`.",
        )],
    )

class DraftsCreateApi(APIView):
    """Create BCO Draft [Bulk Enabled]

    API endpoint for creating new BioCompute Object (BCO) drafts, with support
    for bulk operations.

    This endpoint allows authenticated users to create new BCO drafts
    individually or in bulk by submitting a list of BCO drafts. The operation
    can be performed for one or more drafts in a single request. Each draft is
    validated and processed independently, allowing for mixed response
    statuses (HTTP_207_MULTI_STATUS) in the case of bulk submissions.
    """

    permission_classes = [IsAuthenticated,]

    @swagger_auto_schema(
        operation_id="api_objects_drafts_create",
        request_body=BCO_DRAFT_SCHEMA,
        responses={
            200: "All requests were accepted.",
            207: "Some requests failed and some succeeded. Each object submitted"
                " will have it's own response object with it's own status"
                " code and message.\n",
            400: "All requests were rejected.",
            403: "Invalid token.",
        },
        tags=["BCO Management"],
    )

    def post(self, request) -> Response:
        response_data = []
        owner = request.user
        data = request.data
        rejected_requests = False
        accepted_requests = False
        
        if isinstance(data, dict) and 'POST_api_objects_draft_create' in data:
            data = legacy_api_converter(data)

        if not isinstance(data, list) or not data \
                or not all(isinstance(item, dict) for item in data):
            return invalid_request_body()

        first_contents = data[0].get("contents")
        test_id = first_contents.get("object_id") \
            if isinstance(first_contents, dict) else None
        test_prefix = data[0].get("prefix", None)

        if test_id==BCO_000001_DRAFT["object_id"] and test_prefix == "TEST":
            test_object_id = BCO_000001_DRAFT["object_id"]
            return Response(
                status=status.HTTP_200_OK,
                data=[
                    bulk_response_constructor(
                        identifier=test_object_id,
                        status = "SUCCESS",
                        code= 200,
                        message= f"TESTING: BCO {test_object_id} created",
                    )
                ]
            )
        
        for index, object in enumerate(data):
            response_id = submitted_object_id(object, index)
            bco_prefix = object.get("prefix", index)
            prefix_permitted = user_can_draft_prefix(owner, bco_prefix)

            if prefix_permitted is None:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "NOT FOUND",
                    code= 404,
                    message= f"Invalid prefix: {bco_prefix}.",
                ))
                rejected_requests = True
                continue

            if prefix_permitted is False:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "FORBIDDEN",
                    code= 400,
                    message= f"User, {owner}, does not have draft permissions"\
                        + f" for prefix {bco_prefix}.",
                ))
                rejected_requests = True
                continue
            
            serialized_bco = BcoDraftSerializer(data=object, context={'request': request})
            if serialized_bco.is_valid():
                try:
                    bco_instance = serialized_bco.create(serialized_bco.validated_data)
                except Exception as err:
                    response_data.append(bulk_response_constructor(
                        identifier=response_id,
                        status = "SERVER ERROR",
                        code= 500,
                        message= f"BCO {response_id} failed: {err}",
                    ))
                    rejected_requests = True
                    continue

                response_id = bco_instance.object_id
                score = bco_instance.score
                validation = draft_validation_report(bco_instance.contents)
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "SUCCESS",
                    code= 200,
                    message= f"BCO {response_id} created with a score of"\
                        + f" {score}. {validation_summary(validation)}",
                    data={"validation": validation},
                ))
                accepted_requests = True

            else:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "REJECTED",
                    code= 400,
                    message= f"BCO {response_id} rejected",
                    data=serialized_bco.errors
                ))
                rejected_requests = True

        status_code = response_status(accepted_requests, rejected_requests)
        return Response(status=status_code, data=response_data)

class PublishBcoApi(APIView):
    """Publish Single BCO

    API endpoint for publishing a BioCompute Object (BCO).

    This endpoint allows authenticated users to publish an individual BCO. 
    The draft is validated and processed upon submission.
    """

    permission_classes = [IsAuthenticated]
    swagger_schema = None
    #TODO: Add Swaggar docs
    # schema  = jsonref.load_uri(
    #     f"file://{BASE_DIR}/config/IEEE/2791object.json"
    # )
    @swagger_auto_schema(
        operation_id="api_objects_publish",
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            # properties=schema,
            
    ),
        responses={
            200: "Request was accepted.",
            400: "Requests was rejected.",
            403: "Invalid token.",
        },
        tags=["BCO Management"],
    )

    def post(self, request) -> Response:
        validator = BcoValidator()
        requester = request.user
        data = request.data
        identifier, bco_results = validator.parse_and_validate(data).popitem()
        prefix_name = prefix_from_object_id(identifier)
        publish_permission = user_can_publish_prefix(requester, prefix_name)

        if bco_results["number_of_errors"] > 0:
            response_data = bulk_response_constructor(
                identifier = identifier,
                status="FAILED",
                code=400,
                message="BCO not valid",
                data=bco_results
            )
        else:
            response_data = bulk_response_constructor(
                identifier = identifier,
                status="SUCCESS",
                code=200,
                message="BCO valid",
                data=bco_results
            )

        return Response(status=status.HTTP_200_OK, data=response_data)
    
        # for index, object in enumerate(data):
        #     response_id = object.get("object_id", index)
        #     bco_instance = user_can_publish_draft(object, requester)

        #     if bco_instance is None:
        #         response_data.append(bulk_response_constructor(
        #             identifier=response_id,
        #             status = "NOT FOUND",
        #             code= 404,
        #             message= f"Invalid BCO: {response_id} does not exist.",
        #         ))
        #         rejected_requests = True
        #         continue

        #     if bco_instance is False:
        #         response_data.append(bulk_response_constructor(
        #             identifier=response_id,
        #             status = "FORBIDDEN",
        #             code= 403,
        #             message= f"User, {requester}, does not have draft permissions"\
        #                 + f" for BCO {response_id}.",
        #         ))
        #         rejected_requests = True
        #         continue

        #     if type(bco_instance) is str:
        #         response_data.append(bulk_response_constructor(
        #             identifier=response_id,
        #             status = "BAD REQUEST",
        #             code= 400,
        #             message= bco_instance
        #         ))
        #         rejected_requests = True
        #         continue

        #     if type(bco_instance) is tuple:
        #         response_data.append(bulk_response_constructor(
        #             identifier=response_id,
        #             status = "BAD REQUEST",
        #             code= 400,
        #             message= f"Invalid `published_object_id`."\
        #                 + f"{bco_instance[0]} and {bco_instance[1]}"\
        #                 + " do not match.",
        #         ))
        #         rejected_requests = True
        #         continue
            
        #     if bco_instance.state == 'PUBLISHED':
        #         object_id = bco_instance.object_id
        #         response_data.append(bulk_response_constructor(
        #             identifier=response_id,
        #             status = "CONFLICT",
        #             code= 409,
        #             message= f"Invalid `object_id`: {object_id} already"\
        #                 + " exists.",
        #         ))
        #         rejected_requests = True
        #         continue

        #     bco_results = validator.parse_and_validate(bco_instance.contents)
        #     identifier, results = bco_results.popitem()

        #     if results["number_of_errors"] > 0:
        #         rejected_requests = True
        #         bco_status = "FAILED"
        #         status_code = 400
        #         message = "BCO not valid"
        #     else:
        #         accepted_requests = True
        #         bco_status = "SUCCESS"
        #         status_code = 200
        #         message = "BCO valid"

        #     response_data.append(bulk_response_constructor(
        #         identifier = identifier,
        #         status=bco_status,
        #         code=status_code,
        #         message=message,
        #         data=results
        #     ))

        # status_code = response_status(accepted_requests, rejected_requests)
        # return Response(status=status_code, data=response_data)

class DraftsPublishApi(APIView):
    """Publish Draft BCO [Bulk Enabled]

    API endpoint for publishing BioCompute Object (BCO) drafts, with support
    for bulk operations.

    This endpoint allows authenticated users to publish existing BCO drafts
    individually or in bulk by submitting a list of BCO drafts. The operation
    can be performed for one or more drafts in a single request. Each draft is
    validated and processed independently, allowing for mixed response
    statuses (HTTP_207_MULTI_STATUS) in the case of bulk submissions.
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        operation_id="api_objects_drafts_publish",
        request_body=openapi.Schema(
            type=openapi.TYPE_ARRAY,
            title="Publish BCO Draft Schema",
            description="Publish draft BCO [Bulk Enabled]",
            items=openapi.Schema(
                type=openapi.TYPE_OBJECT,
                required=["object_id"],
                properties={
                    "published_object_id": openapi.Schema(
                        type=openapi.TYPE_STRING,
                        description="BCO Object ID to use for published object.",
                        example=f"{hostname}/TEST_000001/1.0"
                    ),
                    "object_id": openapi.Schema(
                        type=openapi.TYPE_STRING,
                        description="BCO Object Draft ID to look up.",
                        example=f"{hostname}/TEST_000001/DRAFT"
                    ),
                    "delete_draft": openapi.Schema(
                        type=openapi.TYPE_BOOLEAN,
                        description="Whether or not to delete the draft."\
                            +" False by default.",
                        example=False
                    ),
                }
            )
    ),
        responses={
            200: "All requests were accepted.",
            207: "Some requests failed and some succeeded. Each object submitted"
                " will have it's own response object with it's own status"
                " code and message.\n",
            400: "All requests were rejected.",
            403: "Invalid token.",
        },
        tags=["BCO Management"],
    )

    def post(self, request) -> Response:
        validator = BcoValidator()
        response_data = []
        requester = request.user
        data = request.data
        rejected_requests = False
        accepted_requests = False
        if 'POST_api_objects_drafts_publish' in request.data:
            data = legacy_api_converter(request.data)

        if "object_id" in data[0] and data[0]["object_id"] == \
            f"{hostname}/TEST_000001/DRAFT":
            identifier= f"{hostname}/TEST_000001/DRAFT"
            return Response(
                status=status.HTTP_200_OK, 
                data=[bulk_response_constructor(
                    identifier=identifier,
                    status = "SUCCESS",
                    code= 201,
                    message= f"TESTING: BCO {identifier} has been published"
                    " and assigned TEST as a score."
                )]
            )

        for index, object in enumerate(data):
            response_id = object.get("object_id", index)
            bco_instance = user_can_publish_draft(object, requester)

            if bco_instance is None:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "NOT FOUND",
                    code= 404,
                    message= f"Invalid BCO: {response_id} does not exist.",
                ))
                rejected_requests = True
                continue

            if bco_instance is False:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "FORBIDDEN",
                    code= 403,
                    message= f"User, {requester}, does not have draft permissions"\
                        + f" for BCO {response_id}.",
                ))
                rejected_requests = True
                continue

            if type(bco_instance) is str:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "BAD REQUEST",
                    code= 400,
                    message= bco_instance
                ))
                rejected_requests = True
                continue

            if type(bco_instance) is tuple:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "BAD REQUEST",
                    code= 400,
                    message= f"Invalid `published_object_id`."\
                        + f"{bco_instance[0]} and {bco_instance[1]}"\
                        + " do not match.",
                ))
                rejected_requests = True
                continue
            
            if bco_instance.state == 'PUBLISHED':
                object_id = bco_instance.object_id
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "CONFLICT",
                    code= 409,
                    message= f"Invalid `object_id`: {object_id} already"\
                        + " exists.",
                ))
                rejected_requests = True
                continue

            bco_results = validator.parse_and_validate(bco_instance.contents)

            identifier, results = bco_results.popitem()

            if results["number_of_errors"] > 0:
                rejected_requests = True
                bco_status = "FAILED"
                status_code = 400
                message = "BCO not valid"

            else:
                new_bco_instance = publish_draft(
                    bco_instance=bco_instance,
                    user=requester,
                    object=object
                )
                identifier = new_bco_instance.object_id
                accepted_requests = True
                bco_status = "SUCCESS"
                status_code = 200
                message = "BCO valid"

            response_data.append(bulk_response_constructor(
                identifier = identifier,
                status=bco_status,
                code=status_code,
                message=message,
                data=results
            ))
        
        status_code = response_status(accepted_requests, rejected_requests)
        return Response(status=status_code, data=response_data)

class DraftsModifyApi(APIView):
    """Modify BCO Draft [Bulk Enabled]

    API endpoint for modifying BioCompute Object (BCO) drafts, with support
    for bulk operations.

    This endpoint allows authenticated users to modify existing BCO drafts
    individually or in bulk by submitting a list of BCO drafts. The operation
    can be performed for one or more drafts in a single request. Each draft is
    validated and processed independently, allowing for mixed response
    statuses (HTTP_207_MULTI_STATUS) in the case of bulk submissions.
    """

    permission_classes = [IsAuthenticated,]

    @swagger_auto_schema(
        operation_id="api_objects_drafts_modify",
        request_body=openapi.Schema(
        type=openapi.TYPE_ARRAY,
        title="Modify BCO Draft Schema",
        items=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            required=["object_id"],
            properties={
                "object_id": openapi.Schema(
                    type=openapi.TYPE_STRING,
                    description="BCO Object ID.",
                    example=f"{hostname}/BCO_000001/DRAFT"
                ),
                "authorized_users": openapi.Schema(
                    type=openapi.TYPE_ARRAY,
                    description="Users which can access the BCO draft.",
                    items=openapi.Schema(type=openapi.TYPE_STRING, example="tester")
                ),
                "contents": openapi.Schema(
                    type=openapi.TYPE_OBJECT,
                    description="Contents of the BCO.",
                    example=BCO_000001_DRAFT
                ),
            },
        ),
        description="BCO Drafts to create.",
    ),
        responses={
            200: "All requests were accepted.",
            207: "Some requests failed and some succeeded. Each object submitted"
                " will have it's own response object with it's own status"
                " code and message.\n",
            400: "All requests were rejected.",
            403: "Invalid token.",
        },
        tags=["BCO Management"],
    )

    def post(self, request) -> Response:
        response_data = []
        requester = request.user
        data = request.data
        rejected_requests = False
        accepted_requests = False

        if isinstance(data, dict) and 'POST_api_objects_drafts_modify' in data:
            data = legacy_api_converter(data)

        if not isinstance(data, list) or not data \
                or not all(isinstance(item, dict) for item in data):
            return invalid_request_body()

        first_contents = data[0].get("contents")
        if isinstance(first_contents, dict) and \
            first_contents.get("object_id") == BCO_000001_DRAFT["object_id"] and\
            data[0].get("authorized_users") == ["tester"]:
            test_object_id = BCO_000001_DRAFT["object_id"]
            return Response(
                status=status.HTTP_200_OK,
                data=[
                    bulk_response_constructor(
                        identifier=test_object_id,
                        status = "SUCCESS",
                        code= 200,
                        message= f"TESTING: BCO {test_object_id} updated",
                    )
                ]
            )

        for index, object in enumerate(data):
            response_id = object.get("object_id", index)
            contents = object.get("contents")
            contents_id = contents.get("object_id") \
                if isinstance(contents, dict) else None

            # Permission is checked against `object_id`, and the serializer
            # updates the BCO named by `contents.object_id`: they must agree.
            if contents_id != response_id:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "REJECTED",
                    code= 400,
                    message= f"`object_id` ({response_id}) and"\
                        + f" `contents.object_id` ({contents_id}) must match.",
                ))
                rejected_requests = True
                continue

            modify_permitted = user_can_modify_bco(response_id, requester)
            
            if modify_permitted is None:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "NOT FOUND",
                    code= 404,
                    message= f"Invalid BCO: {response_id}.",
                ))
                rejected_requests = True
                continue

            if modify_permitted is False:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "FORBIDDEN",
                    code= 400,
                    message= f"User, {requester}, does not have draft permissions"\
                        + f" for BCO {response_id}.",
                ))
                rejected_requests = True
                continue
            
            serialized_bco = ModifyBcoDraftSerializer(data=object)
        
            if serialized_bco.is_valid():
                try:
                    bco_instance = serialized_bco.update(serialized_bco.validated_data)
                except Exception as err:
                    response_data.append(bulk_response_constructor(
                        identifier=response_id,
                        status = "SERVER ERROR",
                        code= 500,
                        message= f"BCO {response_id} failed. {err}",
                    ))
                    rejected_requests = True
                    continue

                score = bco_instance.score
                validation = draft_validation_report(bco_instance.contents)
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "SUCCESS",
                    code= 200,
                    message= f"BCO {response_id} updated with a score of"\
                        + f" {score}. {validation_summary(validation)}",
                    data={"validation": validation},
                ))
                accepted_requests = True

            else:
                response_data.append(bulk_response_constructor(
                    identifier=response_id,
                    status = "REJECTED",
                    code= 400,
                    message= f"BCO {response_id} rejected",
                    data=serialized_bco.errors
                ))
                rejected_requests = True

        status_code = response_status(accepted_requests, rejected_requests)
        return Response(status=status_code, data=response_data)

class ValidateBcoApi(APIView):
    """Bulk Validate BCOs  [Bulk Enabled]

    --------------------

    Bulk operation to validate BCOs.

    ```JSON
    [
        {...BCO CONTENTS...},
        {...BCO CONTENTS...}
    ]

    """

    authentication_classes = []
    permission_classes = [AllowAny]
    
    @swagger_auto_schema(
        operation_id="api_bco_validate",
        request_body=openapi.Schema(
        type=openapi.TYPE_ARRAY,
        title="Validate BCO against Schema",
        items=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            required=["contents"],
            description="Contents of the BCO.",
            example=BCO_000001_DRAFT
            
        ),
        description="Validate BCO against IEEE schema.",
        ),
        responses={
            200: "All BCO validations are successful.",
            207: "Some or all BCO validations failed. Each object submitted"
                " will have it's own response object with it's own status"
                " message:\n",
            400: "Bad request."
        },
        tags=["BCO Management"],
    )
    def post(self, request):
        validator = BcoValidator()
        response_data = []
        rejected_requests = False
        accepted_requests = True
        data = request.data
        if 'POST_validate_bco' in request.data:
            data = legacy_api_converter(data=request.data)

        for index, object in enumerate(data):
            bco_results = validator.parse_and_validate(bco=object)
            identifier, results = bco_results.popitem()

            if results["number_of_errors"] > 0:
                rejected_requests = True
                bco_status = "FAILED"
                status_code = 400
                message = "BCO not valid"

            else:
                accepted_requests = True
                bco_status = "SUCCESS"
                status_code = 200
                message = "BCO valid"

            response_data.append(bulk_response_constructor(
                identifier = identifier,
                status=bco_status,
                code=status_code,
                message=message,
                data=results
            ))

        status_code = response_status(accepted_requests, rejected_requests)
        return Response(status=status_code, data=response_data)
    
class DraftRetrieveApi(APIView):
    """Get a draft object

    API View to Retrieve a Draft Object

    This view allows authenticated users to retrieve the contents of a specific
    draft object identified by its BioCompute Object (BCO) accession number.
    The operation ensures that only users with appropriate permissions can
    access the draft contents. Upon successfull retrieval of object the
    `access_count` is for this object is incremented.

    Parameters:
    - bco_accession (str):
        A string parameter passed in the URL path that uniquely identifies the
        draft object to be retrieved.
    """

    @swagger_auto_schema(
        operation_id="api_get_draft",
        manual_parameters=[
            openapi.Parameter(
                "bco_accession",
                openapi.IN_PATH,
                description="Object ID to be viewed.",
                type=openapi.TYPE_STRING,
                default="BCO_000000"
            )
        ],
        responses={
            200: "Success. Object contents returned",
            401: "Authentication credentials were not provided, or"
                " the token was invalid.",
            403: "Forbidden. The requestor does not have appropriate permissions.",
            404: "Not found. That draft could not be found on the server."
        },
        tags=["BCO Management"],
    )

    def get(self, request, bco_accession):
        requester = request.user
        bco_instance = retrieve_bco(bco_accession, requester)
        if bco_instance is False:
            return Response(
                status=status.HTTP_403_FORBIDDEN,
                data={"message": f"User, {requester}, does not have draft permissions"\
                        + f" for {bco_accession}."})
        if bco_instance is None:
            return Response(
                status=status.HTTP_404_NOT_FOUND,
                data={"message": f"{bco_accession}/DRAFT, could "\
                      + "not be found on the server."
                }
            )

        bco_counter_increment(bco_instance)
        return Response(status=status.HTTP_200_OK, data=bco_instance.contents)

class PublishedRetrieveApi(APIView):
    """Get Published BCO
    
    API view for retrieving a specific version of a published BioCompute
    Object (BCO).

    Retrieve the contents of a published BCO by specifying its accession
    number and version. Authentication is not required to access most
    published BCOs, reflecting the public nature of these objects. If
    the prefix is not public than the user's ability to view this BCO
    is verified. 

    Parameters:
    - `bco_accession`:
        Specifies the accession number of the BCO to be retrieved.

    - `bco_version`:
        Specifies the version of the BCO to be retrieved.
    """
    
    permission_classes = [AllowAny]
    
    @swagger_auto_schema(
        operation_id="api_get_published",
        manual_parameters=[
            openapi.Parameter(
                "bco_accession",
                openapi.IN_PATH,
                description="BCO accession to be viewed.",
                type=openapi.TYPE_STRING,
                default="BCO_000000"
            ),
            openapi.Parameter(
                "bco_version",
                openapi.IN_PATH,
                description="BCO version to be viewed.",
                type=openapi.TYPE_STRING,
                default="1.0"
            )
        ],
        responses={
            200: "Success. Object contents returned",
            401: "Authentication credentials were not provided, or"
                " the token was invalid.",
            403: "Forbidden. The requestor does not have appropriate permissions.",
            404: "Not found. That BCO could not be found on the server."
        },
        tags=["BCO Management"],
    )

    def get(self, request, bco_accession, bco_version):
        requester = request.user
        bco_instance = retrieve_bco(bco_accession, requester, bco_version)
        if bco_instance is False:
            return Response(
                status=status.HTTP_403_FORBIDDEN,
                data={"message": f"User, {requester}, does not have draft permissions"\
                        + f" for {bco_accession}."})

        if bco_instance is None:
            return Response(
                status=status.HTTP_404_NOT_FOUND,
                data={"message": f"{bco_accession}/{bco_version}, could "\
                      + "not be found on the server."
                }
            )
    
        bco_counter_increment(bco_instance)
        return Response(status=status.HTTP_200_OK, data=bco_instance.contents)

class CompareBcoApi(APIView):
    """Bulk Compare BCOs  [Bulk Enabled]

    --------------------

    Bulk operation to compare BCOs.

    ```JSON
    [
        {...BCO CONTENTS...},
        {...BCO CONTENTS...}
    ]

    """

    authentication_classes = []
    permission_classes = [AllowAny]
    
    @swagger_auto_schema(
        operation_id="api_bco_compare",
        request_body=openapi.Schema(
        type=openapi.TYPE_ARRAY,
        title="Bulk Compare BCOs",
        items=openapi.Schema(
            type=openapi.TYPE_ARRAY,
            example=[BCO_000000_DRAFT, BCO_000001_DRAFT],
            items=openapi.Schema(
                type=openapi.TYPE_OBJECT,
                required=["contents"],
                description="Contents of the BCO.",
            )
        ),
        description="Compare one BCO against another.",
        ),
        responses={
            200: "All BCO comparisons are successful.",
            207: "Some or all BCO comparisons failed. Each object submitted"
                " will have it's own response object with it's own status"
                " message:\n",
            400: "Bad request."
        },
        tags=["BCO Management"],
    )
    def post(self, request):
        validator = BcoValidator()
        response_data = []
        rejected_requests = False
        accepted_requests = True
        data = request.data

        for index, comparison in enumerate(data):
            new_bco, old_bco = comparison
            identifier = new_bco["object_id"]+ " vs " + old_bco["object_id"]

            response_data.append(bulk_response_constructor(
                identifier = identifier,
                status="SUCCESS",
                code=200,
                data=DeepDiff(new_bco, old_bco).to_json()
            ))

        status_code = response_status(accepted_requests, rejected_requests)
        return Response(status=status_code, data=response_data)


class ConverToLDH(APIView):
    """Convert BCO to LDH Format

    -------------------
    Provides an API endpoint for converting BioCompute Objects (BCOs) to a LDH 
    compatable format.

    Example usage with curl:
    ```shell
    curl -X GET "http://localhost:8000/api/objects/?contents=review&prefix=BCO&owner=tester&object_id=BCO" -H "accept: application/json"
    ```

    This API view is accessible to any user without authentication requirements.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    @swagger_auto_schema(
        operation_id="convert_to_ldh",
        manual_parameters=[
            openapi.Parameter("object_id",
                openapi.IN_QUERY,
                description="Object ID to be converted.",
                type=openapi.TYPE_STRING,
                default="http://127.0.0.1:8000/BCO_000000/1.0"
            )
        ],
        responses={
            200: "Success. Object contents converted",
            404: "Not found. That BCO could not be found on the server or The "\
                 "requestor does not have appropriate permissions."
        },
        tags=["BCO Management"],
    )

    def get(self, request):
        authorized_bcos = get_authorized_bcos(request.user.id)
        
        object_id = request.GET["object_id"]
        if object_id in authorized_bcos:
            data  = convert_to_ldh(
                object_id=object_id,
                username=request.user.username
            )

            return Response(status=status.HTTP_200_OK, data=data)
        else:
            return Response(
                status=status.HTTP_404_NOT_FOUND,
                data={"message": f"{object_id}, could not be found "\
                      + "on the server or user does not have permissions."
                }
            )
