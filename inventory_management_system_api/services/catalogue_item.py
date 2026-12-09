"""
Module for providing a service for managing catalogue items using the `CatalogueItemRepo` and `CatalogueCategoryRepo`
repositories.
"""

from collections import Counter
from typing import Annotated, Any, List, Optional

from fastapi import Depends
from pydantic import ValidationError
from pymongo.client_session import ClientSession

from inventory_management_system_api.core.config import config
from inventory_management_system_api.core.consts import (
    ERROR_TYPE_DUPLICATE_RECORD,
    ERROR_TYPE_MISSING_RECORD,
    ERROR_TYPE_NON_LEAF_CATALOGUE_CATEGORY,
)
from inventory_management_system_api.core.database import start_session_transaction
from inventory_management_system_api.core.exceptions import (
    ChildElementsExistError,
    InvalidActionError,
    InvalidObjectIdError,
    MissingRecordError,
    NonLeafCatalogueCategoryError,
    ReplacementForObsoleteCatalogueItemError,
)
from inventory_management_system_api.core.object_storage_api_client import ObjectStorageAPIClient
from inventory_management_system_api.models.catalogue_item import CatalogueItemIn, CatalogueItemOut
from inventory_management_system_api.models.item import ItemIn
from inventory_management_system_api.models.setting import SparesDefinitionOut
from inventory_management_system_api.repositories.catalogue_category import CatalogueCategoryRepo
from inventory_management_system_api.repositories.catalogue_item import CatalogueItemRepo
from inventory_management_system_api.repositories.item import ItemRepo
from inventory_management_system_api.repositories.manufacturer import ManufacturerRepo
from inventory_management_system_api.repositories.setting import SettingRepo
from inventory_management_system_api.schemas.catalogue_item import (
    CATALOGUE_ITEM_WITH_CHILD_NON_EDITABLE_FIELDS,
    CatalogueItemPatchSchema,
    CatalogueItemPostSchema,
    PropertyPostSchema,
)
from inventory_management_system_api.schemas.validation import BulkValidationResultSchema, ValidationResultSchema
from inventory_management_system_api.services import utils


class CatalogueItemService:
    """
    Service for managing catalogue items.
    """

    def __init__(
        self,
        catalogue_item_repository: Annotated[CatalogueItemRepo, Depends(CatalogueItemRepo)],
        catalogue_category_repository: Annotated[CatalogueCategoryRepo, Depends(CatalogueCategoryRepo)],
        item_repository: Annotated[ItemRepo, Depends(ItemRepo)],
        manufacturer_repository: Annotated[ManufacturerRepo, Depends(ManufacturerRepo)],
        setting_repository: Annotated[SettingRepo, Depends(SettingRepo)],
    ) -> None:
        """
        Initialise the `CatalogueItemService` with `CatalogueItemRepo`, `CatalogueCategoryRepo`, `ItemRepo` and
        `ManufacturerRepo` repos.

        :param catalogue_item_repository: The `CatalogueItemRepo` repository to use.
        :param catalogue_category_repository: The `CatalogueCategoryRepo` repository to use.
        :param item_repository: The `ItemRepo` repository to use.
        :param manufacturer_repository: The `ManufacturerRepo` repository to use.
        :param setting_repository: The `SettingRepo` repository to use.
        """
        self._catalogue_item_repository = catalogue_item_repository
        self._catalogue_category_repository = catalogue_category_repository
        self._item_repository = item_repository
        self._manufacturer_repository = manufacturer_repository
        self._setting_repository = setting_repository

    def create(
        self, catalogue_item: CatalogueItemPostSchema, session: Optional[ClientSession] = None
    ) -> CatalogueItemOut:
        """
        Create a new catalogue item.

        The method checks if the catalogue category exists in the database and raises a `MissingRecordError` if it does
        not. It also checks if the category is not a leaf category and raises a `NonLeafCatalogueCategoryError` if it
        is. It then processes the properties.

        :param catalogue_item: The catalogue item to be created.
        :param session: PyMongo ClientSession to use for the creation operation itself.
        :return: The created catalogue item.
        :raises MissingRecordError: If the catalogue category does not exist, and/or the manufacturer does not exist
        :raises NonLeafCatalogueCategoryError: If the catalogue category is not a leaf category.
        """
        catalogue_category_id = catalogue_item.catalogue_category_id
        catalogue_category = self._catalogue_category_repository.get(catalogue_category_id)
        if not catalogue_category:
            raise MissingRecordError(f"No catalogue category found with ID '{catalogue_category_id}'")

        if catalogue_category.is_leaf is False:
            raise NonLeafCatalogueCategoryError("Cannot add catalogue item to a non-leaf catalogue category")

        manufacturer_id = catalogue_item.manufacturer_id
        manufacturer = self._manufacturer_repository.get(manufacturer_id)
        if not manufacturer:
            raise MissingRecordError(f"No manufacturer found with ID '{manufacturer_id}'")

        obsolete_replacement_catalogue_item_id = catalogue_item.obsolete_replacement_catalogue_item_id
        if obsolete_replacement_catalogue_item_id and not self._catalogue_item_repository.get(
            obsolete_replacement_catalogue_item_id
        ):
            raise MissingRecordError(f"No catalogue item found with ID '{obsolete_replacement_catalogue_item_id}'")

        defined_properties = catalogue_category.properties
        supplied_properties = catalogue_item.properties if catalogue_item.properties else []
        supplied_properties = utils.process_properties(defined_properties, supplied_properties)

        # Obtain current spares definition to determine if the number of spares should be None (when its undefined)
        # or 0 (when its defined)
        spares_definition = self._setting_repository.get(SparesDefinitionOut)

        return self._catalogue_item_repository.create(
            CatalogueItemIn(
                **{
                    **catalogue_item.model_dump(),
                    "properties": supplied_properties,
                },
                number_of_spares=0 if spares_definition else None,
            ),
            session=session,
        )

    def bulk_create(self, catalogue_items: List[CatalogueItemPostSchema]) -> List[CatalogueItemOut]:
        """
        Creates catalogue items in bulk.

        Uses the single create method, but wrapped within a transaction so either all succeed or none do. Will
        fail fast the moment it encounters an error, so for detailed information on what went wrong and where
        `verify` should be used instead.

        :param catalogue_items: The catalogue items to be created.
        :return: List of created catalogue items.
        """
        created_catalogue_items = []
        with start_session_transaction("creating bulk catalogue items") as session:
            for catalogue_item in catalogue_items:
                created_catalogue_items.append(self.create(catalogue_item, session=session))
        return created_catalogue_items

    def get(self, catalogue_item_id: str) -> Optional[CatalogueItemOut]:
        """
        Retrieve a catalogue item by its ID.

        :param catalogue_item_id: The ID of the catalogue item to retrieve.
        :return: The retrieved catalogue item, or `None` if not found.
        """
        return self._catalogue_item_repository.get(catalogue_item_id)

    def list(self, catalogue_category_id: Optional[str]) -> List[CatalogueItemOut]:
        """
        Retrieve all catalogue items.

        :param catalogue_category_id:  The ID of the catalogue category to filter catalogue items by.
        :return: A list of catalogue items, or an empty list if no catalogue items are retrieved.
        """
        return self._catalogue_item_repository.list(catalogue_category_id)

    def name_lookup(self, names: list[str]) -> dict[str, list[str]]:
        """
        Look up the IDs of catalogue items by their names.

        The comparison is case-insensitive and ignores any leading/trailing whitespace on both the requested names
        and any already stored in the database.

        As catalogue item names are not unique, each name maps to a list of the IDs of all matching catalogue items.
        Any name with no matching catalogue items maps to an empty list. Any duplicate names in the input only appear
        once in the result.

        :param names: List of catalogue item names to look up.
        :return: Dictionary mapping each requested name to a list of the IDs of the matching catalogue items.
        """
        name_to_ids: dict[str, list[str]] = {name: [] for name in names}

        # Maps each normalised (case-insensitive, trimmed) name to the requested name(s) that produced it, so that a
        # matching catalogue item - whose stored name may differ in case/whitespace from what was requested - can be
        # attributed back to every requested name it satisfies
        normalised_to_requested: dict[str, list[str]] = {}
        for name in names:
            # Gets the list already stored for this normalised name, creating an empty one first if needed, then
            # adds the original (non-normalised) name onto it
            normalised_to_requested.setdefault(name.strip().lower(), []).append(name)

        for catalogue_item in self._catalogue_item_repository.list_ids_by_names(names):
            normalised_name = catalogue_item["name"].strip().lower()
            for requested_name in normalised_to_requested[normalised_name]:
                name_to_ids[requested_name].append(str(catalogue_item["_id"]))
        return name_to_ids

    # pylint:disable=too-many-branches
    # pylint:disable=too-many-locals
    # pylint:disable=too-many-statements
    def update(self, catalogue_item_id: str, catalogue_item: CatalogueItemPatchSchema) -> CatalogueItemOut:
        """
        Update a catalogue item by its ID.

        If the properties are being updated, it also processes them.

        Moving a catalogue item to a different catalogue category without supplying new properties is only
        permitted when the destination category defines exactly the same properties as the current one (ignoring
        IDs). When this happens, the property IDs of the catalogue item, and of every item belonging to it, are
        remapped to those of the new catalogue category. If new properties are supplied as part of the same
        request, they are instead processed against the destination category directly, and no remapping occurs
        (this is only possible when the catalogue item has no items).

        :param catalogue_item_id: The ID of the catalogue item to update.
        :param catalogue_item: The catalogue item containing the fields that need to be updated.
        :raises MissingRecordError: If the catalogue item doesn't exist.
        :raises ChildElementsExistError: If updating a property that is not allowed to be edited when there are child
                                         entities, and there are child entities currently.
        :raises MissingRecordError: If the catalogue category doesn't exist.
        :raises NonLeafCatalogueCategoryError: If the catalogue category isn't a leaf category.
        :raises InvalidActionError: If moving the catalogue item between categories with different properties without
                                    explicitly specifying them.
        :raises MissingRecordError: If the manufacturer doesn't exist.
        :raises MissingRecordError: If the obsolete replacement catalogue item doesn't exist.
        :return: The updated catalogue item.
        """
        update_data = catalogue_item.model_dump(exclude_unset=True)

        stored_catalogue_item = self.get(catalogue_item_id)
        if not stored_catalogue_item:
            raise MissingRecordError(f"No catalogue item found with ID '{catalogue_item_id}'")

        # If any of these, need to ensure the catalogue item has no child elements
        if any(key in update_data for key in CATALOGUE_ITEM_WITH_CHILD_NON_EDITABLE_FIELDS):
            if self._catalogue_item_repository.has_child_elements(catalogue_item_id):
                raise ChildElementsExistError(
                    f"Catalogue item with ID '{catalogue_item_id}' has child elements and cannot be updated"
                )

        catalogue_category = None
        remapping_item_properties = False
        old_to_new_property_id_map: dict[str, str] = {}
        if (
            "catalogue_category_id" in update_data
            and catalogue_item.catalogue_category_id != stored_catalogue_item.catalogue_category_id
        ):
            catalogue_category = self._catalogue_category_repository.get(catalogue_item.catalogue_category_id)
            if not catalogue_category:
                raise MissingRecordError(
                    f"No catalogue category found with ID '{catalogue_item.catalogue_category_id}'"
                )

            if catalogue_category.is_leaf is False:
                raise NonLeafCatalogueCategoryError("Cannot add catalogue item to a non-leaf catalogue category")

            # If the catalogue category ID is updated but no catalogue item properties are supplied then we
            # only allow the item to be moved provided that the two categories expect exactly the same properties.
            # The property IDs of the catalogue item, and of any items belonging to it, then need remapping to the
            # new catalogue category's property IDs.
            if "properties" not in update_data:
                remapping_item_properties = True
                current_catalogue_category = self._catalogue_category_repository.get(
                    stored_catalogue_item.catalogue_category_id
                )

                # Ensure the properties are the same in every way ignoring the ids
                invalid_action_error_message = (
                    "Cannot move catalogue item to a category with different properties without "
                    "specifying the new properties"
                )
                if len(current_catalogue_category.properties) != len(catalogue_category.properties):
                    raise InvalidActionError(invalid_action_error_message)

                for current_catalogue_category_prop, catalogue_category_prop in zip(
                    current_catalogue_category.properties, catalogue_category.properties
                ):
                    if not current_catalogue_category_prop.is_equal_without_id(catalogue_category_prop):
                        raise InvalidActionError(invalid_action_error_message)
                    old_to_new_property_id_map[current_catalogue_category_prop.id] = catalogue_category_prop.id

                # The IDs of the properties need to be updated to those of the new catalogue category
                for stored_catalogue_item_prop in stored_catalogue_item.properties:
                    stored_catalogue_item_prop.id = old_to_new_property_id_map[stored_catalogue_item_prop.id]

        if "manufacturer_id" in update_data and catalogue_item.manufacturer_id != stored_catalogue_item.manufacturer_id:
            manufacturer = self._manufacturer_repository.get(catalogue_item.manufacturer_id)
            if not manufacturer:
                raise MissingRecordError(f"No manufacturer found with ID '{catalogue_item.manufacturer_id}'")

        if "obsolete_replacement_catalogue_item_id" in update_data:
            obsolete_replacement_catalogue_item_id = catalogue_item.obsolete_replacement_catalogue_item_id
            if (
                obsolete_replacement_catalogue_item_id
                and obsolete_replacement_catalogue_item_id
                != stored_catalogue_item.obsolete_replacement_catalogue_item_id
                and not self._catalogue_item_repository.get(obsolete_replacement_catalogue_item_id)
            ):
                raise MissingRecordError(f"No catalogue item found with ID '{obsolete_replacement_catalogue_item_id}'")

        if "properties" in update_data:
            if not catalogue_category:
                catalogue_category = self._catalogue_category_repository.get(
                    stored_catalogue_item.catalogue_category_id
                )

            defined_properties = catalogue_category.properties
            supplied_properties = catalogue_item.properties
            update_data["properties"] = utils.process_properties(defined_properties, supplied_properties)

        catalogue_item_in = CatalogueItemIn(**{**stored_catalogue_item.model_dump(), **update_data})

        if not remapping_item_properties:
            return self._catalogue_item_repository.update(catalogue_item_id, catalogue_item_in)

        # Moving to a new catalogue category also requires remapping the property IDs of every item belonging to
        # this catalogue item, so both updates need to succeed or fail together
        with start_session_transaction("moving catalogue item to a different catalogue category") as session:
            updated_catalogue_item = self._catalogue_item_repository.update(
                catalogue_item_id, catalogue_item_in, session=session
            )
            self._remap_item_property_ids(catalogue_item_id, old_to_new_property_id_map, session=session)
        return updated_catalogue_item

    def _remap_item_property_ids(
        self, catalogue_item_id: str, old_to_new_property_id_map: dict[str, str], session: ClientSession
    ) -> None:
        """
        Remaps the property IDs of every item belonging to a catalogue item, mirroring the remap already applied to
        the catalogue item's own properties when it is moved to a different catalogue category.

        :param catalogue_item_id: The ID of the catalogue item whose items should be updated.
        :param old_to_new_property_id_map: Mapping of each property ID in the catalogue item's previous catalogue
                                           category to the corresponding property ID in its new one.
        :param session: PyMongo ClientSession to use for database operations.
        """
        items = self._item_repository.list(system_id=None, catalogue_item_id=catalogue_item_id, session=session)
        for item in items:
            for item_property in item.properties:
                item_property.id = old_to_new_property_id_map[item_property.id]
            self._item_repository.update(item.id, ItemIn(**item.model_dump()), session=session)

    def delete(self, catalogue_item_id: str, access_token: Optional[str] = None) -> None:
        """
        Delete a catalogue item by its ID.

        :param catalogue_item_id: The ID of the catalogue item to delete.
        :param access_token: The JWT access token to use for auth with the Object Storage API if object storage enabled.
        :raises ChildElementsExistError: If the catalogue item has child elements.
        :raises ReplacementForObsoleteCatalogueItemError: If the catalogue item is the replacement for at least one
                                                          obsolete catalogue item.
        """
        if self._catalogue_item_repository.has_child_elements(catalogue_item_id):
            raise ChildElementsExistError(
                f"Catalogue item with ID '{catalogue_item_id}' has child elements and cannot be deleted"
            )

        if self._catalogue_item_repository.is_replacement_for(catalogue_item_id):
            raise ReplacementForObsoleteCatalogueItemError(
                f"Catalogue item with ID '{catalogue_item_id}' is the replacement for at least one obsolete catalogue "
                "item and cannot be deleted"
            )

        # First, attempt to delete any attachments and/or images that might be associated with this catalogue item.
        if config.object_storage.enabled:
            ObjectStorageAPIClient.delete_attachments(catalogue_item_id, access_token)
            ObjectStorageAPIClient.delete_images(catalogue_item_id, access_token)

        self._catalogue_item_repository.delete(catalogue_item_id)

    # pylint:disable=too-many-statements
    def _validate_create(
        self,
        index: int,
        catalogue_item_data: dict[str, Any],
        is_duplicate_name_in_data: bool,
        is_duplicate_name_in_db: bool,
    ) -> ValidationResultSchema:
        """
        Performs validation of a single set of catalogue item creation data returning any errors.

        This includes the same validation, as the `create` function without creating or modifying any resources. This
        also collects and returns any validation errors instead of failing fast.

        :param index: Index of the catalogue item being validated.
        :param catalogue_item_data: Catalogue item data to verify.
        :param is_duplicate_name_in_data: Whether another catalogue item within the same set of bulk data shares this
            catalogue item's name.
        :param is_duplicate_name_in_db: Whether a catalogue item with the same name already exists in the database.
        :return: Schema containing the validation warnings/errors that been found within the data.
        """
        warnings = []
        errors = []
        # This records any errors from basic schema validation including the properties
        try:
            CatalogueItemPostSchema(**catalogue_item_data)
        except ValidationError as exc:
            errors.extend(exc.errors())

        # Check the catalogue category exists (if defined)
        catalogue_category_id = catalogue_item_data.get("catalogue_category_id")
        catalogue_category = None
        if catalogue_category_id is not None:
            try:
                catalogue_category = self._catalogue_category_repository.get(catalogue_category_id)
            except InvalidObjectIdError:
                # Ignore invalid object ID, treat as missing
                pass
            if catalogue_category is None:
                errors.append(
                    utils.create_custom_validation_error_details(
                        error_type=ERROR_TYPE_MISSING_RECORD,
                        error_message=f"No catalogue category found with ID '{catalogue_category_id}'",
                        error_location=("catalogue_category_id",),
                        error_input=catalogue_category_id,
                    )
                )
            # If exists, ensure the category can take new catalogue items (i.e. is a leaf category)
            elif not catalogue_category.is_leaf:
                errors.append(
                    utils.create_custom_validation_error_details(
                        error_type=ERROR_TYPE_NON_LEAF_CATALOGUE_CATEGORY,
                        error_message="Cannot add catalogue item to a non-leaf catalogue category",
                        error_location=("catalogue_category_id",),
                        error_input=catalogue_category_id,
                    )
                )

        # If defined, check obsolete replacement item exists
        obsolete_replacement_catalogue_item_id = catalogue_item_data.get("obsolete_replacement_catalogue_item_id")
        if obsolete_replacement_catalogue_item_id is not None:
            obsolete_replacement_catalogue_item = None
            try:
                obsolete_replacement_catalogue_item = self._catalogue_item_repository.get(
                    obsolete_replacement_catalogue_item_id
                )
            except InvalidObjectIdError:
                # Ignore invalid object ID, treat as missing
                pass
            if obsolete_replacement_catalogue_item is None:
                errors.append(
                    utils.create_custom_validation_error_details(
                        error_type=ERROR_TYPE_MISSING_RECORD,
                        error_message=f"No catalogue item found with ID '{obsolete_replacement_catalogue_item_id}'",
                        error_location=("obsolete_replacement_catalogue_item_id",),
                        error_input=obsolete_replacement_catalogue_item_id,
                    )
                )

        # Check the manufacturer exists (if defined)
        manufacturer_id = catalogue_item_data.get("manufacturer_id")
        if manufacturer_id is not None:
            manufacturer = None
            try:
                manufacturer = self._manufacturer_repository.get(manufacturer_id)
            except InvalidObjectIdError:
                # Ignore invalid object ID, treat as missing
                pass
            if not manufacturer:
                errors.append(
                    utils.create_custom_validation_error_details(
                        error_type=ERROR_TYPE_MISSING_RECORD,
                        error_message=f"No manufacturer found with ID '{manufacturer_id}'",
                        error_location=("manufacturer_id",),
                        error_input=manufacturer_id,
                    )
                )

        # Check for any duplicate names, both within the provided data and within the database. Only string names are
        # checked here - anything else indicates a schema error that is already reported above. A duplicate within
        # the provided data takes precedence over one in the database, as the two are not mutually exclusive and only
        # one warning is wanted per item.
        name = catalogue_item_data.get("name")
        if isinstance(name, str):
            if is_duplicate_name_in_data:
                warnings.append(
                    utils.create_custom_validation_error_details(
                        error_type=ERROR_TYPE_DUPLICATE_RECORD,
                        error_message=f"Duplicate name '{name}' found within the provided catalogue items",
                        error_location=("name",),
                        error_input=name,
                    )
                )
            elif is_duplicate_name_in_db:
                warnings.append(
                    utils.create_custom_validation_error_details(
                        error_type=ERROR_TYPE_DUPLICATE_RECORD,
                        error_message=f"Duplicate record found with the same name '{name}'",
                        error_location=("name",),
                        error_input=name,
                    )
                )

        # pylint: disable=duplicate-code
        # Now validate any properties. Anything other than a list is ignored here as it will already have been
        # reported as a schema error above, and there is nothing further that can be done with it.
        supplied_properties = catalogue_item_data.get("properties")
        if not isinstance(supplied_properties, list):
            supplied_properties = []
        # NOTE: Basic schema validation of properties has already occurred at this point from using
        #       CatalogueItemPostSchema above, we dont want to capture those errors again.
        #       While we cant validate those properties that dont pass the basic checks, we can
        #       at least attempt to perform additional validation on those that do.
        property_schemas = []

        for supplied_property in supplied_properties:
            try:
                property_schemas.append(PropertyPostSchema.model_validate(supplied_property))
            except ValidationError:
                pass
        # pylint: enable=duplicate-code

        # Perform validation of the properties - can only be done assuming a valid catalogue category has been found
        if catalogue_category:
            utils.process_properties(catalogue_category.properties, property_schemas, errors)

        if warnings:
            warnings = ValidationError.from_exception_data(
                title="Catalogue item validation error",
                line_errors=warnings,
            ).errors()
        if errors:
            errors = ValidationError.from_exception_data(
                title="Catalogue item validation error",
                line_errors=errors,
            ).errors()
        return ValidationResultSchema(index=index, warnings=warnings, errors=errors)

    # pylint:enable=too-many-statements

    def bulk_validate_create(self, catalogue_items_data: List[dict[str, Any]]) -> BulkValidationResultSchema:
        """
        Performs validation of bulk catalogue item creation data returning any errors.

        :param catalogue_items_data: Catalogue items data to verify.
        :return: Schema containing the validation warnings/errors that been found within the data.
        """
        # Count occurrences of each name (case-insensitive, trimmed) across the request so that effectively identical
        # values are treated as duplicates. Non-string/missing names are skipped - they have nothing valid to compare
        # and are reported as schema errors instead.
        name_counts = Counter(
            catalogue_item_data["name"].strip().lower()
            for catalogue_item_data in catalogue_items_data
            if isinstance(catalogue_item_data.get("name"), str)
        )

        # A normalised name used by more than one catalogue item is a duplicate within the request itself. This needs
        # checking separately from the database, as the database check only catches duplicates that already exist
        # there.
        duplicate_names_in_data = {name for name, count in name_counts.items() if count > 1}

        # Query the database once per distinct normalised name in the request rather than once per catalogue item, as
        # multiple catalogue items may share the same name. Names already duplicated within the provided data are
        # skipped, as that warning takes precedence and the database result would never be used.
        duplicate_names_in_db = {
            name
            for name in name_counts.keys() - duplicate_names_in_data
            if self._catalogue_item_repository.is_duplicate_name(name)
        }

        results = []
        for index, catalogue_item_data in enumerate(catalogue_items_data):
            name = catalogue_item_data.get("name")
            normalised_name = name.strip().lower() if isinstance(name, str) else None

            # A catalogue item is flagged as a duplicate (in the data/database) if its own normalised name is one of
            # the ones found above
            results.append(
                self._validate_create(
                    index,
                    catalogue_item_data,
                    is_duplicate_name_in_data=normalised_name in duplicate_names_in_data,
                    is_duplicate_name_in_db=normalised_name in duplicate_names_in_db,
                )
            )

        return BulkValidationResultSchema(results=results)
