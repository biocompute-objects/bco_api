#!/usr/bin/env python3
# biocopmute/services.py

import datetime
import functools
import os
import glob
import copy
import json
import jsonref
import jsonschema
import re
from hashlib import sha256
from biocompute.models import Bco
from biocompute.selectors import object_id_deconstructor, datetime_converter
from copy import deepcopy
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from prefix.models import Prefix
from prefix.services import prefix_counter_increment
from rest_framework import serializers
from simplejson.errors import JSONDecodeError
from requests.exceptions import ConnectionError as RequestsConnectionError

"""BioCompute Services

Service functions for working with BCOs
"""

HOSTNAME = settings.PUBLIC_HOSTNAME
BASE_DIR = settings.BASE_DIR

IEEE_2791_URI = "https://w3id.org/ieee/ieee-2791-schema/2791object.json"
SCHEMA_DIR = os.path.join(BASE_DIR, "config", "schemas")

# Accepted spellings of the IEEE 2791 base schema URI.
_IEEE_URI_RE = re.compile(
    r"^https?://(?:www\.)?w3id\.org/ieee/ieee-2791-schema/(?:2791object\.json)?$"
)
# Extension schemas are published both under w3id.org and on GitHub, e.g.
#   http://www.w3id.org/biocompute/extension_domain/1.2.0/dataset/dataset_extension.json
#   https://raw.githubusercontent.com/biocompute-objects/extension_domain/1.1.0/scm/scm_extension.json
_EXTENSION_URI_RE = re.compile(
    r"^https?://(?:www\.)?"
    r"(?:w3id\.org/biocompute|raw\.githubusercontent\.com/biocompute-objects)"
    r"/extension_domain/(?P<version>\d+\.\d+\.\d+)"
    r"/(?P<name>[a-z_]+)/(?P=name)_extension\.json$"
)
# jsonschema messages embed a repr of the offending value, which can be an
# entire domain. Keep messages readable.
_MAX_MESSAGE_LENGTH = 500
_MAX_SUB_ERRORS = 10


@functools.lru_cache(maxsize=None)
def _load_validator(schema_path: str) -> jsonschema.Draft7Validator:
    """Load a local schema file (resolving its relative $refs) once."""

    schema = jsonref.load_uri(f"file://{schema_path}")
    return jsonschema.Draft7Validator(schema)


def local_schema_path(schema_uri) -> str:
    """Map a schema URI to the copy bundled with this server.

    Returns the file path, or None if this server has no copy. Schemas are
    never fetched from the network: the URI comes from the submitted BCO, and
    fetching it would let any client make this server request any URL.
    """

    if not isinstance(schema_uri, str):
        return None
    if _IEEE_URI_RE.match(schema_uri):
        return os.path.join(SCHEMA_DIR, "2791", "2791object.json")
    match = _EXTENSION_URI_RE.match(schema_uri)
    if match:
        path = os.path.join(
            SCHEMA_DIR,
            match["version"],
            f"{match['name']}_extension.json",
        )
        if os.path.isfile(path):
            return path
    return None


def _format_path(parts) -> str:
    """Render a JSON path as e.g. provenance_domain.contributors[0].name"""

    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or "(root)"


def _json_pointer(parts) -> str:
    """Render a JSON path as an RFC 6901 pointer."""

    return "".join(
        "/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts
    )


def _truncate(message: str) -> str:
    if len(message) <= _MAX_MESSAGE_LENGTH:
        return message
    return message[:_MAX_MESSAGE_LENGTH] + "... [truncated]"


def _error_record(error, prefix=()) -> dict:
    """Turn a jsonschema ValidationError into a structured error report."""

    parts = list(prefix) + list(error.absolute_path)
    record = {
        "path": _format_path(parts),
        "pointer": _json_pointer(parts),
        "domain": str(parts[0]) if parts else None,
        "keyword": error.validator,
        "message": _truncate(error.message),
        "schema_path": "/".join(str(p) for p in error.absolute_schema_path),
    }
    if error.validator == "required" and isinstance(error.validator_value, list):
        instance = error.instance if isinstance(error.instance, dict) else {}
        record["missing"] = [
            field for field in error.validator_value if field not in instance
        ]
    # anyOf / oneOf failures only say "not valid under any of the given
    # schemas"; the sub-errors explain why.
    if error.context:
        ranked = sorted(error.context, key=jsonschema.exceptions.relevance)
        record["sub_errors"] = [
            {
                "path": _format_path(list(prefix) + list(sub.absolute_path)),
                "keyword": sub.validator,
                "message": _truncate(sub.message),
            }
            for sub in ranked[:_MAX_SUB_ERRORS]
        ]
    return record


def _legacy_detail(record: dict) -> str:
    """The original `error_detail` string format: "[a][b][0]: message"."""

    path = "".join(
        f"[{p}]" for p in record["pointer"].split("/")[1:]
    ).replace("~1", "/").replace("~0", "~")
    return f"{path}: {record['message']}" if path else record["message"]


class BcoValidator:
    """BCO Validator

    Validates BioCompute Objects (BCOs) against the IEEE 2791 schema and any
    extension schemas they declare, using the schema copies bundled in
    config/schemas.
    """

    @staticmethod
    def load_schema(schema_uri):
        """Return the Draft7Validator for a schema URI, or None if this server
        has no copy of that schema."""

        path = local_schema_path(schema_uri)
        if path is None:
            return None
        return _load_validator(path)

    @staticmethod
    def _iter_errors(validator, instance, prefix=()):
        errors = sorted(
            validator.iter_errors(instance),
            key=lambda e: [str(p) for p in e.absolute_path],
        )
        return [_error_record(error, prefix) for error in errors]

    def validate_json(self, schema_uri, json_object, prefix=()):
        """Validate a JSON object against the schema at `schema_uri`.

        Returns a list of structured error records, empty if valid, or None if
        the schema is not available on this server.
        """

        validator = self.load_schema(schema_uri)
        if validator is None:
            return None
        return self._iter_errors(validator, json_object, prefix)

    def parse_and_validate(self, bco):
        """Validate a BCO against the IEEE 2791 schema and its extensions.

        Parameters:
        - bco (dict): The BioCompute Object contents to validate.

        Returns:
        - dict: {object_id: results}, where results holds:
          - valid (bool)
          - number_of_errors (int)
          - errors (list of dict): one record per problem, with `path`,
            `pointer` (RFC 6901), `domain`, `keyword` (the failed JSON Schema
            keyword), `message`, `schema_path`, and where relevant `missing`
            (absent required fields) and `sub_errors` (why anyOf/oneOf failed)
          - error_detail (list of str): the same errors as "[path]: message"
            strings, the format earlier versions returned
          - warnings (list of str): things that were not checked, such as an
            extension whose schema this server does not have
          - score (int)
        """

        identifier = "Unknown"
        if isinstance(bco, dict):
            identifier = bco.get("object_id") or "Unknown"
        errors = []
        warnings = []
        score = 0

        if not isinstance(bco, dict):
            errors.append({
                "path": "(root)",
                "pointer": "",
                "domain": None,
                "keyword": "type",
                "message": "BCO contents must be a JSON object, got "
                    f"{type(bco).__name__}.",
                "schema_path": "type",
            })
        else:
            # Always validate against IEEE 2791, whatever spec_version claims.
            errors.extend(self.validate_json(IEEE_2791_URI, bco))

            spec_version = bco.get("spec_version")
            if spec_version is not None and \
                    not (isinstance(spec_version, str)
                         and _IEEE_URI_RE.match(spec_version)):
                errors.append({
                    "path": "spec_version",
                    "pointer": "/spec_version",
                    "domain": "spec_version",
                    "keyword": "const",
                    "message": f"Unsupported spec_version {spec_version!r}. "
                        f"Expected the IEEE 2791 schema, {IEEE_2791_URI}. The "
                        "BCO was validated against IEEE 2791.",
                    "schema_path": "properties/spec_version",
                })

            usability_domain = bco.get("usability_domain")
            if isinstance(usability_domain, list):
                score = sum(
                    len(s) for s in usability_domain if isinstance(s, str)
                )

            extensions = bco.get("extension_domain", [])
            if isinstance(extensions, list):
                for index, extension in enumerate(extensions):
                    if not isinstance(extension, dict):
                        continue  # Reported by the base schema.
                    schema_uri = extension.get("extension_schema")
                    if schema_uri is None:
                        continue  # Reported by the base schema.
                    extension_errors = self.validate_json(
                        schema_uri,
                        extension,
                        prefix=("extension_domain", index),
                    )
                    if extension_errors is None:
                        warnings.append(
                            f"extension_domain[{index}]: extension schema "
                            f"{schema_uri!r} is not available on this server, "
                            "so this extension was not validated."
                        )
                    else:
                        errors.extend(extension_errors)

        return {
            identifier: {
                "valid": not errors,
                "number_of_errors": len(errors),
                "errors": errors,
                "error_detail": [_legacy_detail(e) for e in errors],
                "warnings": warnings,
                "score": score,
            }
        }


def validate_contents_is_object(value):
    """BCO contents must be a JSON object; anything else cannot be stored,
    scored or validated as a BCO."""

    if not isinstance(value, dict):
        raise serializers.ValidationError(
            f"BCO contents must be a JSON object, got {type(value).__name__}."
        )
    return value


class ModifyBcoDraftSerializer(serializers.Serializer):
    """Serializer for modifying draft BioCompute Objects (BCO).

    This serializer is used to validate and serialize data related to the
    update of BCO drafts.

    Attributes:
    - contents (JSONField): 
        The contents of the BCO in JSON format.
    - authorized_users (ListField): 
        A list of usernames authorized to access the BCO, besides the owner.

    Methods:
    - validate: Validates the incoming data for updating a BCO draft.
    - update: Updates a BCO instance based on the validated data.
    """
    contents = serializers.JSONField(validators=[validate_contents_is_object])
    authorized_users = serializers.ListField(child=serializers.CharField(), required=False)

    def validate(self, attrs):
        """BCO Modify Draft Validator

        Parameters:
        - attrs (dict): 
            The incoming data to be validated.

        Returns:
        - dict:
            The validated data.

        Raises:
        - serializers.ValidationError: If any validation checks fail.
        """

        errors = {}
        request = self.context.get('request')

        if 'authorized_users' in attrs:
            for user in attrs['authorized_users']:
                try:
                    User.objects.get(username=user)
                except Exception as err:
                    errors['authorized_users'] =f"Invalid user: {user}"

        if errors:
            raise serializers.ValidationError(errors)

        return attrs

    @transaction.atomic
    def update(self, validated_data):
        """
        """

        authorized_usernames = validated_data.pop('authorized_users', [])
        bco_instance = Bco.objects.get(
            object_id = validated_data['contents']['object_id']
        )
        bco_instance.contents = validated_data['contents']
        bco_instance.last_update=timezone.now()
        bco_contents = bco_instance.contents
        # Drafts may be incomplete: only stamp `modified` if there is a
        # provenance_domain to stamp.
        if isinstance(bco_contents.get("provenance_domain"), dict):
            bco_contents["provenance_domain"]["modified"] = datetime_converter(
                timezone.now()
            )
        etag = generate_etag(bco_contents)
        bco_instance.contents['etag'] = etag
        score = bco_score(bco_instance=bco_instance)
        bco_instance.save()
        if authorized_usernames:
            authorized_users = User.objects.filter(
                username__in=authorized_usernames
            )
            bco_instance.authorized_users.set(authorized_users)

        return bco_instance

class BcoDraftSerializer(serializers.Serializer):
    """Serializer for drafting BioCompute Objects (BCO).

    This serializer is used to validate and serialize data related to the
    creation or update of BCO drafts. It handles the initial data validation
    including the existence of users specified as authorized users, the
    validity of the prefix, and the construction or validation of the object_id
    if provided.

    Attributes:
    - object_id (URLField, optional): 
        The unique identifier of the BCO, which should be a URL. This field is
        not required for creation as it can be generated.
    - contents (JSONField): 
        The contents of the BCO in JSON format.
    - prefix (CharField): 
        A short alphanumeric prefix related to the BCO. Defaults to 'BCO'.
    - authorized_users (ListField): 
        A list of usernames authorized to access the BCO, besides the owner.

    Methods:
    - validate: Validates the incoming data for creating or updating a BCO draft.
    - create: Creates a new BCO instance based on the validated data.
    """

    object_id = serializers.URLField(required=False)
    contents = serializers.JSONField(validators=[validate_contents_is_object])
    prefix = serializers.CharField(max_length=5, min_length=3, default="BCO")
    authorized_users = serializers.ListField(child=serializers.CharField(), required=False)

    def validate(self, attrs):
        """BCO Draft Validator

        Validates the presence and correctness of 'authorized_users' and
        'prefix'. If 'object_id' is provided, it validates the format and 
        uniqueness of it. Adds the request's user as the owner of the BCO.

        Parameters:
        - attrs (dict): The incoming data to be validated.

        Returns:
        - dict: The validated data with additional fields such as 'owner' and
        potentially modified 'prefix'.

        Raises:
        - serializers.ValidationError: If any validation checks fail.
        """

        errors = {}
        request = self.context.get('request')
        attrs["owner"] = request.user

        if 'authorized_users' in attrs:
            for user in attrs['authorized_users']:
                try:
                    User.objects.get(username=user)
                except Exception as err:
                    errors['authorized_users'] =f"Invalid user: {user}"

        try:
            attrs['prefix'] = Prefix.objects.get(prefix=attrs['prefix'])
            attrs['prefix_name'] = attrs['prefix'].prefix
        except Prefix.DoesNotExist as err:
            errors['prefix'] = 'Invalid prefix.'
            raise serializers.ValidationError(errors)

        if 'object_id' in attrs:
            id_errors = validate_bco_object_id(
                attrs['object_id'],
                attrs['prefix_name']
            )
            if id_errors != 0:
                errors["object_id"] = id_errors

        if errors:
            raise serializers.ValidationError(errors)

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        """Creates a new BCO instance based on the validated data.

        If 'object_id' is not provided in the validated data, it generates one.
        The `etag` is then generated after the BCO is created. 
        It also handles the creation of the BCO instance and setting up the
        many-to-many relationships for 'authorized_users'.

        Parameters:
        - validated_data (dict): The validated data used to create the BCO.

        Returns:
        - Bco: The newly created Bco instance.
        """

        validated_data.pop('prefix_name')
        authorized_usernames = validated_data.pop('authorized_users', [])
        if 'object_id' not in validated_data:
            object_id = create_bco_id(validated_data['prefix'])
            validated_data['object_id'] = object_id
            validated_data['contents']['object_id'] = object_id

        
        bco_instance = Bco.objects.create(
            **validated_data, last_update=timezone.now()
        )
        bco_contents = deepcopy(bco_instance.contents)
        etag = generate_etag(bco_contents)
        bco_instance.contents['etag'] = etag
        score = bco_score(bco_instance=bco_instance)
        if authorized_usernames:
            authorized_users = User.objects.filter(
                username__in=authorized_usernames
            )
            bco_instance.authorized_users.set(authorized_users)

        bco_instance.save()
        return bco_instance

def validate_bco_object_id(object_id: str, prefix_name: str):
    """Validate BCO object ID

    Function to validate a proposed BCO object_id. Will reject the ID if the
    following constraints are not met:
      1. Correct hostname for this BCODB instance
      2. Prefix submitted is not in the object_id
      3. The object_id already exists
    """
    errors = []
    
    if HOSTNAME not in object_id:
        errors.append("Object ID does not conform to the required format. "\
            + f"The hostname {HOSTNAME} is not in {object_id}")
    if prefix_name not in object_id:
        errors.append(f"Object ID, {object_id}, does not contain the "\
         + f"submitted prefix, {prefix_name}.")

    if not Bco.objects.filter(object_id=object_id).exists():
        pass
    else:
        errors.append(f"That object_id, {object_id}, already exists.")

    if errors:
        return errors
    return 0

def create_bco_id(prefix_instance: Prefix) -> str:
    """Create BCO object_id

    Constructs a BCO object_id using a Prefix model instance.
    Ensures uniqueness by incrementing the prefix's counter until a unique ID
    is found.
    """

    unique_id_found = False
    
    while not unique_id_found:
        count = prefix_counter_increment(prefix_instance)
        bco_identifier = format(count, "06d")
        bco_id = f"{HOSTNAME}/{prefix_instance.prefix}_{bco_identifier}/DRAFT"

        if not Bco.objects.filter(object_id=bco_id).exists():
            unique_id_found = True
    
    return bco_id

def bco_counter_increment(bco_instance: Bco) -> int:
    """BCO Counter Increment 
    
    Increments the access count for a BioCompute Object (BCO).

    This function is designed to track the number of times a specific BCO has
    been accessed or viewed. It increments the `access_count` field of the
    provided BCO instance by one and saves the update to the database.

    Parameters:
    - bco_instance (Bco):
        An instance of the BCO model whose access count is to be incremented.

    Returns:
    - int:
        The updated access count of the BCO instance after incrementing.
    """
    
    bco_instance.access_count = F('access_count') + 1
    bco_instance.save()

    bco_instance.refresh_from_db()

    return bco_instance.access_count

def generate_etag(bco_contents: dict) -> str:
    """Genreate ETag

    Generates a SHA-256 hash etag for a BioCompute Object (BCO).

    The etag serves as a string-type, read-only value that protects the BCO
    from internal or external alterations without proper validation. It is
    generated by hashing the contents of the BCO using the SHA-256 hash
    function. To ensure the integrity and uniqueness of the etag, the
    'object_id', 'spec_version', and 'etag' fields are excluded from the hash
    generation process.

    Parameters:
    - bco_contents (dict):
        The contents of the BCO, from which the etag will be generated.

    Returns:
    - str: 
        A SHA-256 hash string acting as the etag for the BCO.
    """
    
    bco_contents_copy = copy.deepcopy(bco_contents)

    for key in ['object_id', 'spec_version', 'etag']:
            bco_contents_copy.pop(key, None)
    
    bco_etag = sha256(json.dumps(bco_contents).encode('utf-8')).hexdigest()
    return bco_etag

def check_etag_validity(bco_contents: dict) -> bool:
    """
    Check the validity of an ETag for a BioCompute Object (BCO).

    This function regenerates the ETag based on the current state of the BCO's contents,
    excluding the 'object_id', 'spec_version', and 'etag' fields, and compares it to the
    provided ETag. If both ETags match, it indicates that the BCO has not been altered in
    a way that affects its ETag, thus confirming its validity.

    Parameters:
    - bco_contents (dict):
        The current contents of the BCO.

    Returns:
    - bool:
        True if the provided ETag matches the regenerated one, False otherwise.
    """
    
    provided_etag = bco_contents.get("etag", "")
    bco_contents_copy = copy.deepcopy(bco_contents)

    for key in ['object_id', 'spec_version', 'etag']:
        bco_contents_copy.pop(key, None)

    regenerated_etag = sha256(json.dumps(bco_contents_copy).encode('utf-8')).hexdigest()

    return provided_etag == regenerated_etag

@transaction.atomic
def publish_draft(bco_instance: Bco, user: User, object: dict):
    """Create Published BCO
    """
    
    new_bco_instance = deepcopy(bco_instance)
    new_bco_instance.id = None
    new_bco_instance.state = "PUBLISHED"
    contents= new_bco_instance.contents
    if "published_object_id" in object:
        new_bco_instance.object_id = object["published_object_id"]
    else:
        version = contents['provenance_domain']['version']
        draft_deconstructed = object_id_deconstructor(object["object_id"])
        draft_deconstructed[-1] = version
        new_bco_instance.object_id = '/'.join(draft_deconstructed[1:])
    contents["object_id"] = new_bco_instance.object_id
    new_bco_instance.last_update = timezone.now()
    contents["provenance_domain"]["modified"] = datetime_converter(
        timezone.now()
    )
    contents["etag"] = generate_etag(contents)
    score = bco_score(bco_instance=new_bco_instance)

    new_bco_instance.save()

    if "delete_draft" in object and object["delete_draft"] is True:
        deleted = delete_draft(bco_instance=bco_instance, user=user)

    return new_bco_instance

def delete_draft(bco_instance:Bco, user:User,):
    """Delete Draft

    Delete draft bco
    """

    if bco_instance.owner == user:
        bco_instance.state = "DELETE"
        bco_instance.save()

    return "deleted"

def bco_score(bco_instance: Bco) -> Bco:
    """BCO Score 

    Process and score BioCompute Objects (BCOs).

    """

    contents = bco_instance.contents

    if "usability_domain" not in contents:
        bco_instance.score = 0
        return bco_instance

    try:
        usability_domain_length = sum(len(s) for s in contents['usability_domain'])
        score = {"usability_domain_length": usability_domain_length}
    except TypeError:
        score = {"usability_domain_length": 0}
        usability_domain_length = 0
    
    # Calculate the base score
    base_score = usability_domain_length

    # Apply the field length modifier
    field_length_modifier = 1.2
    base_score *= field_length_modifier

    # Check for the existence of the error domain
    error_domain_exists = "error_domain" in contents
    if error_domain_exists:
        base_score += 5

    # Apply the parametric object multiplier
    parametric_object_count = len(contents.get('parametric_objects', []))
    parametric_object_multiplier = 1.1
    base_score *= (parametric_object_multiplier ** parametric_object_count)

    # Add score for each reviewer object (up to 5)
    reviewer_object_count = min(5, len(contents.get('reviewer_objects', [])))
    base_score += reviewer_object_count

    # Finalize the score
    bco_instance.score = base_score

    return bco_instance

def convert_to_ldh(object_id, username):
    """
    """

    data = Bco.objects.get(object_id=object_id).contents
    contents = {}
    contents['entType'] = 'BioCompute Object'
    contents['entIri'] = data['object_id']
    contents['entId'] = data['object_id'].split('/')[-2]
    contents['modified'] = datetime.datetime.utcnow().isoformat()+'Z'
    contents['modifier'] = username
    contents['entContent'] = {}


    # contents['id'] = get_id()
    # contents['IdFor'] = get_id_for()
    contents['entAliases'] = [contents['entId'], contents['entIri'], contents['entType']]


    try:
        contents['entContent']['provenance'] = data['provenance_domain']
    except KeyError:
        pass
    try:
        contents['entContent']['usability'] = data['usability_domain']
    except KeyError:
        pass
    try:
        contents['entContent']['description'] = data['description_domain']
    except KeyError:
        pass
    try:
        contents['entContent']['execution'] = data['execution_domain']
    except KeyError:
        pass
    try:
        contents['entContent']['io'] = data['io_domain']
    except KeyError:
        pass
    try:
        contents['entContent']['parametric'] = data['parametric_domain']
    except KeyError:
        pass

    print(contents)
    return contents

