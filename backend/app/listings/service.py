from fastapi import HTTPException

from app.access import CONSUMER
from app.listings.models import ProductListing, get_utc_now_iso
from app.listings.repository import ListingRepository
from app.listings.schemas import ListingRead

class ListingService:
    def __init__(self, db, user):
        self.db = db
        self.user = user
        self.repo = ListingRepository(db, user)

    def get(self, listing_id, lock=False):
        item = self.repo.get_by_id(listing_id, lock)
        if not item:
            raise HTTPException(404, "Product not found.")
        return item

    def describe(self, item):
        read = ListingRead.model_validate(item)
        if self.user.role == CONSUMER:
            read.can_update = False
            read.can_delete = False
        else:
            read.can_update = True
            read.can_delete = True
        return read

    @staticmethod
    def validate(data):
        if data.available_qty_kg > data.total_yield_kg:
            raise HTTPException(422, "Available quantity cannot exceed total yield.")
        if data.b2b_moq_kg < data.b2c_moq_kg:
            raise HTTPException(422, "Wholesale MOQ must be at least the retail MOQ.")

    def create(self, data):
        self.validate(data)
        item = ProductListing(**data.model_dump(), farmer_id=self.user.id)
        self.db.add(item)
        self.db.commit()
        return self.describe(item)

    def update(self, listing_id, data):
        item = self.get(listing_id, lock=True)
        patch = data.model_dump(exclude_unset=True)
        for field, value in patch.items():
            setattr(item, field, value)
        self.validate(item)
        item.updated_at = get_utc_now_iso()
        self.db.commit()
        return self.describe(item)
