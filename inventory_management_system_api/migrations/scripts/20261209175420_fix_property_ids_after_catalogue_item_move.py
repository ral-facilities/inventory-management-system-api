"""
Module providing a migration that fixes catalogue item and item property IDs left pointing at a previous catalogue
category's properties after the catalogue item was moved to a new one.
"""

# Expect some duplicate code inside migrations as models can be duplicated
# pylint: disable=invalid-name
# pylint: disable=duplicate-code

import logging

from pymongo.client_session import ClientSession
from pymongo.collection import Collection
from pymongo.database import Database

from inventory_management_system_api.migrations.base import BaseMigration

logger = logging.getLogger()


def _remap_properties(
    properties: list[dict], property_ids_by_name: dict, category_id, document_description: str
) -> tuple[list[dict], bool]:
    """
    Builds a new list of catalogue item/item properties with their IDs remapped to match the current property IDs
    defined on their catalogue category, identifying the correct replacement by name.

    This does not write anything to the database - it only computes what the properties should be.

    If a property's name no longer exists in the catalogue category, there is nothing to remap it to so an error is
    raised which aborts the migration.

    :param properties: The properties to remap.
    :param property_ids_by_name: Mapping of property name to its current ID, as defined in the catalogue category
                                 the properties should belong to.
    :param category_id: ID of the catalogue category the properties should belong to, included in the error message
                        only - not used for the remapping itself.
    :param document_description: Short description of the document the properties belong to, e.g.
                                 "catalogue item '<id>'" or "item '<id>'", included in the error message only.
    :return: Tuple of the (possibly remapped) properties, and whether any changes were made.
    :raises RuntimeError: If a property's name does not exist in the catalogue category at all.
    """

    changed = False
    remapped_properties = []
    for prop in properties:
        new_id = property_ids_by_name.get(prop["name"])
        if new_id is None:
            raise RuntimeError(
                f"Could not find a property named '{prop['name']}' in catalogue category '{category_id}' - "
                f"property with ID '{prop['_id']}' on {document_description} cannot be fixed automatically"
            )
        if new_id != prop["_id"]:
            prop = {**prop, "_id": new_id}
            changed = True
        remapped_properties.append(prop)
    return remapped_properties, changed


class Migration(BaseMigration):
    """
    Migration that fixes catalogue item and item property IDs left pointing at a previous catalogue category's
    properties after the catalogue item was moved to a new one.
    """

    description = (
        "Fixes catalogue item and item property IDs left pointing at a previous catalogue category's properties "
        "after the catalogue item was moved to a new one"
    )

    def __init__(self, database: Database):
        self._catalogue_categories_collection: Collection = database.catalogue_categories
        self._catalogue_items_collection: Collection = database.catalogue_items
        self._items_collection: Collection = database.items

    def forward(self, session: ClientSession):
        """Applies database changes."""

        # Find the catalogue items and items whose property IDs don't match their catalogue category's current
        # properties
        mismatched_catalogue_items = list(
            self._catalogue_items_collection.aggregate(
                [
                    {
                        "$lookup": {
                            "from": "catalogue_categories",
                            "localField": "catalogue_category_id",
                            "foreignField": "_id",
                            "as": "category",
                        }
                    },
                    {"$unwind": "$category"},
                    {
                        "$match": {
                            "$expr": {
                                "$gt": [
                                    {"$size": {"$setDifference": ["$properties._id", "$category.properties._id"]}},
                                    0,
                                ]
                            }
                        }
                    },
                    {"$project": {"catalogue_category_id": 1, "properties": 1}},
                ],
                session=session,
            )
        )

        # Items don't reference a catalogue category directly, so their category is resolved here via their catalogue
        # item instead
        mismatched_items = list(
            self._items_collection.aggregate(
                [
                    {
                        "$lookup": {
                            "from": "catalogue_items",
                            "localField": "catalogue_item_id",
                            "foreignField": "_id",
                            "as": "catalogueItem",
                        }
                    },
                    {"$unwind": "$catalogueItem"},
                    {
                        "$lookup": {
                            "from": "catalogue_categories",
                            "localField": "catalogueItem.catalogue_category_id",
                            "foreignField": "_id",
                            "as": "category",
                        }
                    },
                    {"$unwind": "$category"},
                    {
                        "$match": {
                            "$expr": {
                                "$gt": [
                                    {"$size": {"$setDifference": ["$properties._id", "$category.properties._id"]}},
                                    0,
                                ]
                            }
                        }
                    },
                    {"$project": {"category_id": "$category._id", "properties": 1}},
                ],
                session=session,
            )
        )

        # Combine into a set the catalogue category IDs referenced by the mismatched catalogue items and items.
        relevant_category_ids = {doc["catalogue_category_id"] for doc in mismatched_catalogue_items} | {
            doc["category_id"] for doc in mismatched_items
        }

        relevant_categories = self._catalogue_categories_collection.find(
            {"_id": {"$in": list(relevant_category_ids)}}, session=session
        )

        # Map of catalogue_category_id -> {property_name: current_property_id}
        category_property_ids_by_name = {
            category["_id"]: {prop["name"]: prop["_id"] for prop in category.get("properties", [])}
            for category in relevant_categories
        }

        fixed_catalogue_item_count = 0
        for catalogue_item in mismatched_catalogue_items:
            category_id = catalogue_item["catalogue_category_id"]
            property_ids_by_name = category_property_ids_by_name[category_id]
            remapped_properties, changed = _remap_properties(
                catalogue_item["properties"],
                property_ids_by_name,
                category_id,
                f"catalogue item '{catalogue_item['_id']}'",
            )
            if not changed:
                continue
            fixed_catalogue_item_count += 1
            self._catalogue_items_collection.update_one(
                {"_id": catalogue_item["_id"]}, {"$set": {"properties": remapped_properties}}, session=session
            )

        fixed_item_count = 0
        for item in mismatched_items:
            category_id = item["category_id"]
            property_ids_by_name = category_property_ids_by_name[category_id]
            remapped_properties, changed = _remap_properties(
                item["properties"], property_ids_by_name, category_id, f"item '{item['_id']}'"
            )
            if not changed:
                continue
            fixed_item_count += 1
            self._items_collection.update_one(
                {"_id": item["_id"]}, {"$set": {"properties": remapped_properties}}, session=session
            )

        logger.info("Fixed property IDs of %d catalogue item(s)", fixed_catalogue_item_count)
        logger.info("Fixed property IDs of %d item(s)", fixed_item_count)

    def backward(self, session: ClientSession):
        """Reverses database changes."""
