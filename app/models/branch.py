"""
SRIBEESonline - Branch & Postal City Models

SQLAlchemy models for branch management and address-to-branch routing.

**Postal city, not post office.** Since migration 052 the place an address is
written in is called a *postal city* everywhere in this codebase and on the
wire — the same Sri Lanka Post office town SribeesExpress calls a postal city,
so one word crosses the integration instead of two.

**The physical names did not change**, and that is deliberate: the tables are
still ``post_office_directory`` / ``post_office_branch_mapping`` and the
columns still ``post_office``. Every deploy replays every ``migrations/*.sql``
from 001 in order (``deploy-backend-ec2.yml`` step 7b), and 018, 026 and 050
create, seed and alter those tables by their old names. Renaming them would make
the next replay recreate an empty ``post_office_directory`` beside the renamed
one, and fail outright on 050's ``COMMENT ON COLUMN``. The Python names carry
the domain vocabulary; ``mapped_column("post_office", ...)`` is the only place
the old word survives, and this note is why.
"""
from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config.database import Base


class Branch(Base):
    """
    Branch model representing a store branch location.

    Each branch serves a geographic area and has its own inventory,
    staff, and marketing configuration.
    """

    __tablename__ = "branches"

    branch_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The postal city the branch itself stands in — where a rider collects its
    # parcels, and so the origin every delivery quote for it is priced from.
    postal_city: Mapped[Optional[str]] = mapped_column("post_office", String(100), nullable=True)
    district: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    province: Mapped[str] = mapped_column(String(100), nullable=False)
    phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    manager_id: Mapped[Optional[UUID]] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("admins.admin_id", ondelete="SET NULL"),
        nullable=True,
    )
    # New branches start inactive: a Super Admin creates the branch, but only
    # its Branch Manager can bring it live (PATCH /admin/branches/{id}/status).
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    # migration 132: Sribees Supply's fulfilment partner fills this branch's Other Products
    fulfilment_partner_active: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    # The SribeesExpress outlet registered for this branch under the ACCOUNT
    # key (contract section 12, migration 052). Only a branch that books with
    # the account-wide key needs one: a branch holding its own key IS its own
    # SribeesExpress client, and that client's registered address is where the
    # rider goes. NULL = not registered (or not needed).
    courier_outlet_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    courier_outlet_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # This branch's own SribeesExpress merchant keys, for a branch that signs
    # with them in its own name. Both environments are held at once so going
    # live is a switch rather than a re-entry. Fernet-encrypted at rest
    # (app/core/crypto.py); never returned by the API, only masked, and only a
    # Super Admin can set them. NULL = book against the account-wide key.
    courier_api_key_test: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    courier_api_key_live: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The webhook signing secret SribeesExpress issued when this branch's own
    # account registered our endpoint, per environment. Encrypted like the keys
    # and never returned: it is only ever used to verify an inbound push.
    courier_webhook_secret_test: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    courier_webhook_secret_live: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Pins this branch to 'test' or 'live' regardless of the account default.
    # NULL = follow the account. Exists for a staged go-live: one branch books
    # real parcels while the rest stay in the sandbox.
    courier_environment: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    courier_api_key_set_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    courier_api_key_set_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    # The branch's daily dispatch rounds, ordered by dispatch_time. Each entry is
    # {"label": str, "dispatch_time": "HH:MM" (24h, Asia/Colombo), "cutoff_minutes": int}.
    # Ordering closes `cutoff_minutes` before the van leaves. Kept per branch
    # rather than globally because a city branch and a regional one genuinely
    # run different timetables. Empty list = not configured yet, which the
    # dashboard surfaces as "no runs configured" rather than inventing one.
    delivery_runs: Mapped[list] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default="[]",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    # Relationships
    manager = relationship("Admin", foreign_keys=[manager_id], backref="managed_branch")
    postal_city_mappings = relationship(
        "PostalCityBranchMapping",
        back_populates="branch",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Branch {self.code}: {self.name}>"

    def to_dict(self) -> dict:
        """Convert branch to dictionary."""
        return {
            "branchId": str(self.branch_id),
            "name": self.name,
            "code": self.code,
            "address": self.address,
            "postalCity": self.postal_city,
            "district": self.district,
            "province": self.province,
            "phone": self.phone,
            "managerId": str(self.manager_id) if self.manager_id else None,
            "isActive": self.is_active,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
        }


class PostalCityBranchMapping(Base):
    """
    Maps postal cities to the branch that serves them.

    Used for address-based branch routing: when a customer selects
    a delivery address, its postal city is looked up in this table
    to resolve which branch_id serves that area.
    """

    __tablename__ = "post_office_branch_mapping"

    mapping_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    postal_city: Mapped[str] = mapped_column(
        "post_office",
        String(100),
        unique=True,
        nullable=False,
        index=True,
        comment="Postal city name — must match addresses.post_office values",
    )
    branch_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("branches.branch_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    branch_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Denormalized branch name for fast reads",
    )
    district: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    province: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    # Relationships
    branch = relationship("Branch", back_populates="postal_city_mappings")

    # B-tree indexes for fast hierarchical filtering (province → district → postal city)
    __table_args__ = (
        Index("idx_po_branch_mapping_province", "province"),
        Index("idx_po_branch_mapping_district", "district"),
        Index("idx_po_branch_mapping_active", "is_active"),
        Index(
            "idx_po_branch_mapping_location_triplet",
            "province", "district", "post_office",
        ),
    )

    def __repr__(self) -> str:
        return f"<PostalCityBranchMapping {self.postal_city} → {self.branch_name}>"

    def to_dict(self) -> dict:
        """Convert mapping to dictionary."""
        return {
            "mappingId": str(self.mapping_id),
            "postalCity": self.postal_city,
            "branchId": str(self.branch_id),
            "branchName": self.branch_name,
            "district": self.district,
            "province": self.province,
            "isActive": self.is_active,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
        }


class PostalCityDirectory(Base):
    """
    Master directory of Sri Lankan postal cities (the "Delivery Zones" catalog).

    This is the source-of-truth list, independent of branch coverage: every
    postal city is tagged with its District and Province. The Admin Dashboard
    manages it (Settings → Delivery Zones), and the Branch form reads from it
    to offer coverage-area options for the selected district.

    Kept in step with SribeesExpress by ``courier_postal_city_service.sync``,
    which is also what fills ``courier_postal_city_id`` — the id every delivery
    quote is keyed on.

    Assigning coverage on a Branch writes ``PostalCityBranchMapping`` rows; this
    directory just says "which postal cities exist and where", not "who serves
    them".
    """

    __tablename__ = "post_office_directory"

    id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    postal_city: Mapped[str] = mapped_column(
        "post_office",
        String(100),
        unique=True,
        nullable=False,
        index=True,
        comment="Postal city name — unique across Sri Lanka",
    )
    district: Mapped[str] = mapped_column(String(100), nullable=False)
    province: Mapped[str] = mapped_column(String(100), nullable=False)
    # Sri Lanka Post code (migration 103). Shown beside the name in the
    # customer picker and copied onto a saved address that has none.
    postal_code: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # is_active is maintained by courier_postal_city_service.sync(): FALSE
    # means SribeesExpress reported on this district and did not list this
    # postal city, i.e. they cannot deliver there yet. Checkout must refuse it
    # rather than quote a parcel that will be rejected at booking.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Switched on by the Super Admin in Service Areas (migration 067). Only a
    # launched postal area is offered to the branch form's coverage picker,
    # and a customer is served there once a branch is mapped to it too
    # (location_rollout_service.served_mapping_clause). Separate from
    # is_active, which is SribeesExpress's "we deliver there".
    is_launched: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    # SribeesExpress's own id for this postal city, from the last sync
    # (migration 052). Quotes and bookings are keyed on it, not on the name.
    courier_postal_city_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    courier_synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Who carries the last mile here, as SribeesExpress reports it (migration
    # 134): 'own' = its riders, 'partner' = handed to ``partner_name``. NULL =
    # not reported = 'own'. ``eta_*`` are working days for a partner area.
    delivery_mode: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    partner_name: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    eta_min_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    eta_max_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        Index("idx_po_directory_province", "province"),
        Index("idx_po_directory_district", "district"),
        Index("idx_po_directory_province_district", "province", "district"),
    )

    def __repr__(self) -> str:
        return f"<PostalCityDirectory {self.postal_city} ({self.district}, {self.province})>"

    def to_dict(self) -> dict:
        """Convert directory entry to dictionary (snake_case wire)."""
        return {
            "id": str(self.id),
            "postal_city": self.postal_city,
            "district": self.district,
            "province": self.province,
            "postal_code": self.postal_code,
            "is_active": self.is_active,
            "is_launched": self.is_launched,
            "courier_postal_city_id": self.courier_postal_city_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
