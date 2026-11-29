# Pyright cannot model runtime scalar values on this module's legacy SQLAlchemy
# declarative Column attributes. Remove these overrides with the Mapped[] migration.
# pyright: reportGeneralTypeIssues=false, reportArgumentType=false, reportAttributeAccessIssue=false, reportReturnType=false
"""
Pricing updater service - fetches latest pricing from AWS.

Pricing is fetched only for the configured AWS_REGION.
Models are stored with two naming conventions:
  - Standard (on-demand): base model ID, e.g. "meta.llama3-3-70b-instruct-v1:0"
  - Cross-Region inference: geographic prefix, e.g. "us.amazon.nova-pro-v1:0"

Claude models are NOT in the AWS Price List API. They are extracted by
combining two public data sources — no browser automation required:
  1. Static HTML from https://aws.amazon.com/bedrock/pricing/ which contains
     ``data-pricing-markup`` attributes with model names and ``{priceOf!...!HASH}``
     token references.
  2. A JSON pricing endpoint at b0.p.awsstatic.com that maps the hash keys to
     actual USD prices, keyed by region display name.
"""

import asyncio
import logging
import re
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, Set, Tuple
import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.config import get_settings
from app.models.model_pricing import ModelPricing
from app.services.pricing import MODEL_CARD_FALLBACK_PRICING, OFFICIAL_PROFILE_PRICING
from app.services.mantle_models import (
    get_mantle_model_regions,
    mantle_pricing_name_to_id,
    refresh_mantle_registry,
)

logger = logging.getLogger(__name__)


class PricingUpdater:
    """Service to update model pricing from AWS sources."""

    # AWS Price List API endpoint
    PRICE_LIST_API_URL = "https://pricing.us-east-1.amazonaws.com"

    def __init__(self, db: AsyncSession):
        self.db = db

    async def update_all_pricing(self) -> Dict[str, int]:
        """
        Update pricing for all models from AWS sources.
        Uses both API and web scraper to get complete pricing data.
        Only fetches pricing for the configured AWS_REGION.

        Returns:
            Dictionary with update statistics
        """
        settings = get_settings()
        stats = {
            "updated": 0,
            "failed": 0,
            "api_count": 0,
            "scraper_count": 0,
            "model_card_count": 0,
            "sources": [],
            "region": settings.AWS_REGION,
        }

        # 0. Discover models so pricing rows can be matched below.
        # Bedrock: dynamic model name → ID mapping keeps the static table minimal.
        # Mantle (OpenAI): refresh the registry so newly launched models get
        # their pricing-page rows matched in this same run — owning the ordering
        # here means every pricing trigger (scheduler, admin, startup) gets a
        # fresh registry without call-site coordination.
        PricingUpdater._dynamic_mapping_cache = self._build_dynamic_mapping()
        await refresh_mantle_registry()

        # Track all base model IDs that already have pricing (from any source)
        found_model_ids: Set[str] = set()

        # 1. Fetch from AWS Price List API (primary — all models)
        api_model_ids: Set[str] = set()
        try:
            api_pricing_data = await self._fetch_from_price_list_api()
            if api_pricing_data:
                api_count = await self._save_pricing_data(api_pricing_data, "api")
                stats["api_count"] = api_count
                stats["updated"] += api_count
                stats["sources"].append("api")
                # Collect base model IDs found in API (without geo prefixes)
                for d in api_pricing_data:
                    base_id = self._strip_prefix(d["model_id"])
                    api_model_ids.add(base_id)
                    found_model_ids.add(base_id)
                logger.info(
                    f"Updated {api_count} pricing records from AWS Price List API"
                )
        except Exception as e:
            logger.warning(f"Failed to fetch from Price List API: {e}")
            stats["failed"] += 1

        # 2. Extract Claude pricing from AWS Bedrock pricing page (secondary)
        # Claude models are not in the AWS Price List API. Pricing is extracted
        # from the static HTML markup + a public JSON pricing endpoint.
        try:
            scraped_pricing_data = await self._scrape_aws_pricing_page()
            if scraped_pricing_data:
                # Only save scraped models NOT already found in API results
                new_scraped = [
                    d
                    for d in scraped_pricing_data
                    if self._strip_prefix(d["model_id"]) not in api_model_ids
                ]
                skipped = len(scraped_pricing_data) - len(new_scraped)
                if skipped > 0:
                    logger.info(
                        f"Skipped {skipped} scraped records already present from API"
                    )
                if new_scraped:
                    scraper_count = await self._save_pricing_data(
                        new_scraped, "aws-scraper"
                    )
                    stats["scraper_count"] = scraper_count
                    stats["updated"] += scraper_count
                    stats["sources"].append("aws-scraper")
                    for d in new_scraped:
                        found_model_ids.add(self._strip_prefix(d["model_id"]))
                    logger.info(
                        f"Updated {scraper_count} pricing records from AWS scraper"
                    )
        except Exception as e:
            logger.warning(f"Failed to scrape AWS pricing page: {e}")
            stats["failed"] += 1

        # 2b. Marketplace-sold models (AmazonBedrockFoundationModels offer).
        #     Third-party models billed through AWS Marketplace (e.g. Writer
        #     Palmyra) are priced only in this separate offer. Used to fill
        #     gaps only: anything already priced above keeps its source, and
        #     OpenAI GPT stays on the model-card catalog.
        try:
            marketplace_data = [
                d
                for d in await self._fetch_marketplace_offer_pricing()
                if self._strip_prefix(d["model_id"]) not in found_model_ids
            ]
            if marketplace_data:
                mp_count = await self._save_pricing_data(
                    marketplace_data, self.MARKETPLACE_OFFER_SOURCE
                )
                stats["updated"] += mp_count
                stats["sources"].append(self.MARKETPLACE_OFFER_SOURCE)
                for d in marketplace_data:
                    found_model_ids.add(self._strip_prefix(d["model_id"]))
                logger.info(
                    f"Added {mp_count} pricing records from the Marketplace offer"
                )
        except Exception as e:
            logger.warning(f"Failed to fetch Marketplace offer pricing: {e}")
            stats["failed"] += 1

        # 3. Back-fill pricing from reference regions for models available
        #    via the fallback region (e.g. GLM routed to us-west-2) but
        #    missing from the configured region's Price List data.
        try:
            backfill_count = await self._backfill_from_reference_region(
                found_model_ids,
            )
            if backfill_count:
                stats["updated"] += backfill_count
                stats["sources"].append("backfill-us-east-1")
                logger.info(
                    f"Back-filled {backfill_count} pricing records from us-east-1"
                )
        except Exception as e:
            logger.warning(f"Failed to back-fill pricing from us-east-1: {e}")

        # 4. Fill exact inference profiles that AWS documents in model cards
        #    but has not yet published in the public Price List catalog.
        try:
            model_card_count = await self.ensure_official_profile_pricing()
            if model_card_count:
                stats["model_card_count"] = model_card_count
                stats["updated"] += model_card_count
                stats["sources"].append("aws-model-card")
                logger.info(
                    f"Added {model_card_count} pricing records from AWS model cards"
                )
        except Exception as e:
            logger.warning(f"Failed to apply AWS model-card pricing: {e}")
            stats["failed"] += 1

        # 4b. Per-modality embedding prices (text tokens/requests, images,
        #     audio/video seconds) live in their own table. Reported in
        #     separate stats so token-pricing "failed" keeps its meaning;
        #     a failure here keeps previously stored embedding prices.
        stats["embedding_count"] = 0
        stats["embedding_failed"] = False
        try:
            embedding_count = await self._update_embedding_pricing()
            stats["embedding_count"] = embedding_count
            if embedding_count:
                stats["sources"].append("aws-embedding-pricing")
                logger.info(f"Updated {embedding_count} embedding pricing records")
        except Exception as e:
            await self.db.rollback()
            stats["embedding_failed"] = True
            logger.warning(f"Failed to update embedding pricing: {e}")

        # 5. Clean up stale cross-region pricing entries
        await self.cleanup_stale_cross_region_entries()

        # Set source summary
        if stats["sources"]:
            stats["source"] = "+".join(stats["sources"])
        else:
            stats["source"] = "none"

        logger.info(
            f"Pricing update completed for region {settings.AWS_REGION}: "
            f"{stats['updated']} total records "
            f"(API: {stats['api_count']}, Scraper: {stats['scraper_count']})"
        )

        return stats

    async def _update_embedding_pricing(self) -> int:
        from app.services.embedding_pricing import (  # pyright: ignore[reportMissingImports]
            update_embedding_pricing,
        )

        return await update_embedding_pricing(self.db)

    async def ensure_official_profile_pricing(self) -> int:
        """Insert source-backed prices for locally available exact profiles.

        AWS model cards can publish a model before the public Price List bulk
        catalog contains it. Existing rows always win so a newer API-derived
        rate is never overwritten by this fallback.
        """
        settings = get_settings()
        from app.services.bedrock import BedrockClient

        profile_ids = BedrockClient.get_instance()._profile_cache._local_profile_ids
        available_ids = set(OFFICIAL_PROFILE_PRICING) & set(profile_ids)
        if not available_ids:
            return await self._ensure_model_card_fallback_pricing(profile_ids)

        result = await self.db.execute(
            select(ModelPricing.model_id).where(
                ModelPricing.region == settings.AWS_REGION,
                ModelPricing.model_id.in_(available_ids),
            )
        )
        existing_ids = {row[0] for row in result.fetchall()}

        pricing_data = []
        for model_id in sorted(available_ids - existing_ids):
            entry = OFFICIAL_PROFILE_PRICING[model_id]
            pricing_data.append(
                {
                    "model_id": model_id,
                    "region": settings.AWS_REGION,
                    "input_price_per_token": entry.short.input,
                    "output_price_per_token": entry.short.output,
                    "cached_input_price_per_token": entry.short.cache_read,
                }
            )

        saved = (
            await self._save_pricing_data(pricing_data, "aws-model-card")
            if pricing_data
            else 0
        )
        return saved + await self._ensure_model_card_fallback_pricing(profile_ids)

    MODEL_CARD_FALLBACK_SOURCE = "aws-model-card-fallback"
    MARKETPLACE_OFFER_SOURCE = "aws-marketplace-offer"

    async def _ensure_model_card_fallback_pricing(self, profile_ids) -> int:
        """Seed published model-card rates the Price List API still lacks.

        A row from any other source (the API, the scraper) is left alone, so
        once AWS publishes the profile in the Price List its rate wins. Rows
        this method wrote earlier are refreshed to track the model card.
        """
        settings = get_settings()
        available_ids = set(MODEL_CARD_FALLBACK_PRICING) & set(profile_ids)
        if not available_ids:
            return 0

        result = await self.db.execute(
            select(ModelPricing.model_id, ModelPricing.source).where(
                ModelPricing.region == settings.AWS_REGION,
                ModelPricing.model_id.in_(available_ids),
            )
        )
        owned_elsewhere = {
            model_id
            for model_id, source in result.fetchall()
            if source != self.MODEL_CARD_FALLBACK_SOURCE
        }

        pricing_data = []
        for model_id in sorted(available_ids - owned_elsewhere):
            rates = MODEL_CARD_FALLBACK_PRICING[model_id].short
            pricing_data.append(
                {
                    "model_id": model_id,
                    "region": settings.AWS_REGION,
                    "input_price_per_token": rates.input,
                    "output_price_per_token": rates.output,
                    "cached_input_price_per_token": rates.cache_read,
                    "cache_write_price_per_token": rates.cache_write,
                }
            )
        if not pricing_data:
            return 0
        return await self._save_pricing_data(
            pricing_data, self.MODEL_CARD_FALLBACK_SOURCE
        )

    async def cleanup_stale_cross_region_entries(self) -> int:
        """Remove cross-region pricing entries not in the profile cache.

        Keeps pricing consistent with get_all_available_models() — any
        cross-region model_id (has a geo prefix) that is not in
        ``_local_profile_ids`` is deleted from the pricing table.

        Can be called standalone (e.g. on startup) or as part of
        ``update_all_pricing()``.

        Returns:
            Number of deleted records.
        """
        settings = get_settings()
        try:
            from app.services.bedrock import BedrockClient

            profile_ids = BedrockClient.get_instance()._profile_cache._local_profile_ids
            if not profile_ids:
                return 0

            all_pricing = await self.db.execute(
                select(ModelPricing).where(
                    ModelPricing.region == settings.AWS_REGION,
                )
            )
            all_records = all_pricing.scalars().all()
            deleted = 0
            for rec in all_records:
                # Only check cross-region entries (those with a geo prefix)
                if rec.model_id != self._strip_prefix(rec.model_id):
                    if rec.model_id not in profile_ids:
                        await self.db.delete(rec)
                        deleted += 1
            if deleted:
                await self.db.commit()
                logger.info(
                    f"Cleaned {deleted} stale cross-region pricing entries "
                    f"not in profile cache for {settings.AWS_REGION}"
                )
            return deleted
        except Exception as e:
            logger.debug(f"Could not clean stale cross-region pricing entries: {e}")
            return 0

    # Regions to try (in order) when back-filling missing pricing.
    _BACKFILL_REGIONS = ["us-east-1", "us-west-2"]

    async def _backfill_from_reference_region(self, already_found: Set[str]) -> int:
        """Back-fill pricing from a reference region for locally-available models.

        Some models (e.g. GLM routed to the us-west-2 fallback) are invocable
        via Bedrock but have no pricing entry in the configured region's Price
        List data.  For those models we fetch the price from a reference region
        (us-east-1, then us-west-2) and store it under the model's actual
        routing region (determined by BedrockClient.resolve_model) so cost
        calculation and display are correct.

        Args:
            already_found: Base model IDs already saved from the primary fetch.

        Returns:
            Number of back-filled records.
        """
        settings = get_settings()
        target_region = settings.AWS_REGION

        # Determine which models are still missing pricing.
        # Check local region AND reference regions, since some models
        # (e.g. GLM) may only exist in certain regions but are routed
        # there transparently by the proxy.
        import boto3

        all_model_ids: Set[str] = set()
        for region in [target_region] + self._BACKFILL_REGIONS:
            try:
                bedrock = boto3.client("bedrock", region_name=region)
                resp = bedrock.list_foundation_models()
                for m in resp.get("modelSummaries", []):
                    mid = m.get("modelId")
                    if mid:
                        all_model_ids.add(mid)
            except Exception as e:
                logger.debug(f"Could not list models from {region}: {e}")

        missing = all_model_ids - already_found

        # Also re-check models whose pricing is stored under the wrong region
        # (e.g. GLM stored under us-west-1 but should be under us-west-2).
        try:
            from app.services.bedrock import BedrockClient

            bc = BedrockClient.get_instance()
            for mid in already_found & all_model_ids:
                _, actual_region = bc.resolve_model(mid)
                if actual_region != target_region:
                    # Model routes to a different region — needs re-backfill
                    missing.add(mid)
        except Exception as e:
            logger.debug(f"Could not check routing regions: {e}")

        if not missing:
            return 0

        logger.info(
            f"Back-fill: {len(missing)} locally-available models missing pricing, "
            f"checking reference regions {self._BACKFILL_REGIONS}"
        )

        # Fetch the full Price List index once (already cached by httpx if warm)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{self.PRICE_LIST_API_URL}/offers/v1.0/aws/AmazonBedrock/current/index.json"
            )
            response.raise_for_status()
            data = response.json()

        products = data.get("products", {})
        terms = data.get("terms", {})

        backfill_data: List[Dict] = []
        filled: Set[str] = set()

        for ref_region in self._BACKFILL_REGIONS:
            if ref_region == target_region:
                continue
            for product_id, product in products.items():
                attrs = product.get("attributes", {})
                if attrs.get("regionCode") != ref_region:
                    continue
                if attrs.get(
                    "feature"
                ) != "On-demand Inference" or self._is_surcharge_usagetype(
                    attrs.get("usagetype", "")
                ):
                    continue

                model_name = attrs.get("model", "")
                inference_type = attrs.get("inferenceType", "")
                model_id = self._map_model_name_to_id(model_name)
                if not model_id or model_id not in missing or model_id in filled:
                    continue

                # We need both input and output — collect pair
                if inference_type not in ("Input tokens", "Output tokens"):
                    continue

                # Find the complementary product
                complement_type = (
                    "Output tokens"
                    if inference_type == "Input tokens"
                    else "Input tokens"
                )
                complement_id = None
                for pid2, p2 in products.items():
                    a2 = p2.get("attributes", {})
                    if (
                        a2.get("regionCode") == ref_region
                        and a2.get("model") == model_name
                        and a2.get("inferenceType") == complement_type
                        and a2.get("feature") == "On-demand Inference"
                        and not self._is_surcharge_usagetype(a2.get("usagetype", ""))
                    ):
                        complement_id = pid2
                        break

                if not complement_id:
                    continue

                if inference_type == "Input tokens":
                    input_id, output_id = product_id, complement_id
                else:
                    input_id, output_id = complement_id, product_id

                input_price = self._extract_price_from_terms(terms, input_id)
                output_price = self._extract_price_from_terms(terms, output_id)

                if input_price is not None and output_price is not None:
                    # Use the model's actual routing region (e.g. us-west-2
                    # for GLM models) so pricing aligns with cost calculation.
                    try:
                        from app.services.bedrock import BedrockClient

                        _, actual_region = BedrockClient.get_instance().resolve_model(
                            model_id
                        )
                    except Exception:
                        actual_region = target_region

                    # Clean up stale entry under wrong region if needed
                    if actual_region != target_region:
                        stale = await self.db.execute(
                            select(ModelPricing).where(
                                ModelPricing.model_id == model_id,
                                ModelPricing.region == target_region,
                            )
                        )
                        stale_rec = stale.scalar_one_or_none()
                        if stale_rec:
                            await self.db.delete(stale_rec)
                            logger.info(
                                f"Removed stale pricing for {model_id} "
                                f"under wrong region {target_region}"
                            )

                    backfill_data.append(
                        {
                            "model_id": model_id,
                            "region": actual_region,
                            "input_price_per_token": input_price,
                            "output_price_per_token": output_price,
                        }
                    )
                    filled.add(model_id)
                    logger.info(
                        f"Back-filled pricing for {model_id} from {ref_region} "
                        f"(routing region: {actual_region})"
                    )

            # Stop trying more reference regions if nothing is missing
            missing -= filled
            if not missing:
                break

        if backfill_data:
            return await self._save_pricing_data(backfill_data, "backfill")
        return 0

    @staticmethod
    def _is_surcharge_usagetype(usagetype: str) -> bool:
        """Batch, latency-optimized, Flex and Priority SKUs share the
        model/inferenceType of the Standard on-demand SKU; they must never
        overwrite its price."""
        usagetype = usagetype.lower()
        return any(
            marker in usagetype
            for marker in ("batch", "latency-optimized", "-flex", "-priority")
        )

    # Standard-tier Marketplace dimensions: tokenType (Grok 4.6) or
    # inferenceType with an optional " global" suffix (Grok 4.7, Kimi K3).
    _MODERN_TOKEN_TYPES = {
        "input_tokens_mantle": "input",
        "output_tokens_mantle": "output",
        "Cache Read Input Tokens": "cache_read",
        "Input tokens": "input",
        "Output tokens": "output",
        "Cache read tokens": "cache_read",
        "Cache write tokens 30m": "cache_write",
    }

    def _add_cache_prices(
        self,
        row: Dict,
        terms: dict,
        cache_read_id: Optional[str],
        cache_write_id: Optional[str],
    ) -> None:
        """Attach published cache rates; a $0 write (Nova) is a real price."""
        if cache_read_id:
            price = self._extract_price_from_terms(terms, cache_read_id)
            if price is not None:
                row["cached_input_price_per_token"] = price
        if cache_write_id:
            price = self._extract_price_from_terms(
                terms, cache_write_id, allow_zero=True
            )
            if price is not None:
                row["cache_write_price_per_token"] = price

    _PRICE_UNIT_TOKENS = {"1k tokens": Decimal(1000), "1m tokens": Decimal(1_000_000)}

    def _extract_price_from_terms(
        self, terms: dict, product_id: str, allow_zero: bool = False
    ) -> Optional[Decimal]:
        """
        Extract per-token price from AWS Price List API terms.

        Honours the dimension's unit: legacy SKUs are priced per 1K tokens,
        newer Marketplace (mantle) SKUs per 1M tokens.

        Args:
            terms: Full terms dictionary from the API
            product_id: Product SKU to look up
            allow_zero: Return 0 for free dimensions (e.g. Nova cache writes)
                instead of treating them as missing

        Returns:
            Price per token as Decimal, or None
        """
        on_demand = terms.get("OnDemand", {}).get(product_id, {})
        for term_data in on_demand.values():
            for dim in term_data.get("priceDimensions", {}).values():
                price_str = dim.get("pricePerUnit", {}).get("USD")
                if not price_str:
                    continue
                price = Decimal(price_str)
                if price == 0 and not allow_zero:
                    continue
                tokens = self._PRICE_UNIT_TOKENS.get(str(dim.get("unit", "")).lower())
                if tokens is None:
                    logger.warning(
                        f"Unknown Price List unit {dim.get('unit')!r} for {product_id}"
                    )
                    return None
                return price / tokens
        return None

    # OpenAI GPT is priced from the model-card catalog, and Claude (with its
    # cache tiers) from the pricing page; this offer lists neither's cache
    # dimensions completely, so it must never stand in for them.
    _MARKETPLACE_SKIP_PROVIDERS = frozenset({"OpenAI", "Anthropic"})

    _MARKETPLACE_TOKEN_TYPES = {
        "Input tokens": "input",
        "Output tokens": "output",
        "Prompt cache read input tokens": "cache_read",
        "Prompt cache write input tokens": "cache_write",
    }

    async def _fetch_marketplace_offer_pricing(self) -> List[Dict]:
        """Standard on-demand token prices from the Marketplace offer.

        Rows are the Region's own rate. They are emitted for the base model
        ID and for the geo profile (Geo CRIS bills at the Region's rate);
        cleanup_stale_cross_region_entries prunes profiles the account
        doesn't have. Long-context, batch and other surcharge dimensions are
        skipped, as for the main offer.
        """
        settings = get_settings()
        region = settings.AWS_REGION
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{self.PRICE_LIST_API_URL}/offers/v1.0/aws/"
                f"AmazonBedrockFoundationModels/current/{region}/index.json"
            )
            response.raise_for_status()
            data = response.json()

        products = data.get("products", {})
        terms = data.get("terms", {})
        by_model: Dict[str, Dict[str, str]] = {}
        usagetypes: Dict[str, List[str]] = {}
        for product_id, product in products.items():
            attrs = product.get("attributes", {})
            model = attrs.get("model")
            if (
                not model
                or attrs.get("regionCode") != region
                or attrs.get("provider") in self._MARKETPLACE_SKIP_PROVIDERS
                or attrs.get("feature") != "On-demand Inference"
            ):
                continue
            usagetype = attrs.get("usagetype", "")
            lowered = usagetype.lower()
            if (
                "long_ctx" in lowered
                or "global" in lowered
                or self._is_surcharge_usagetype(usagetype)
            ):
                continue
            kind = self._MARKETPLACE_TOKEN_TYPES.get(attrs.get("inferenceType", ""))
            if kind:
                by_model.setdefault(model, {})[kind] = product_id
                usagetypes.setdefault(model, []).append(usagetype)

        from app.services.bedrock import BedrockClient

        geo_prefix = BedrockClient.get_geo_prefix(region)
        rows: List[Dict] = []
        unmatched = []
        for model, kinds in by_model.items():
            if "input" not in kinds or "output" not in kinds:
                continue
            input_price = self._extract_price_from_terms(terms, kinds["input"])
            output_price = self._extract_price_from_terms(terms, kinds["output"])
            if input_price is None or output_price is None:
                continue
            base_id = self._map_price_list_model(model, usagetypes.get(model, []))
            if not base_id:
                unmatched.append(model)
                continue
            for model_id in (base_id, f"{geo_prefix}.{base_id}"):
                row = {
                    "model_id": model_id,
                    "region": region,
                    "input_price_per_token": input_price,
                    "output_price_per_token": output_price,
                }
                self._add_cache_prices(
                    row, terms, kinds.get("cache_read"), kinds.get("cache_write")
                )
                rows.append(row)
        if unmatched:
            logger.info(f"Marketplace offer models without a mapping: {unmatched}")
        return rows

    async def _fetch_from_price_list_api(self) -> List[Dict]:
        """
        Fetch pricing from AWS Price List API.
        Only fetches for the configured AWS_REGION.
        Distinguishes Standard (on-demand) from Cross-Region inference.

        Standard products:
          - feature = "On-demand Inference"
          - inferenceType = "Input tokens" / "Output tokens"
          - Stored as base model ID

        Cross-Region products:
          - usagetype contains "cross-region-global"
          - inferenceType = "Text Input Tokens" / "Text Output Tokens"
          - Stored with geographic prefix (e.g., "us.")

        Returns:
            List of pricing dictionaries
        """
        settings = get_settings()
        target_region = settings.AWS_REGION
        pricing_data = []

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{self.PRICE_LIST_API_URL}/offers/v1.0/aws/AmazonBedrock/current/index.json"
            )
            response.raise_for_status()
            data = response.json()

            products = data.get("products", {})
            terms = data.get("terms", {})

            # Collect products for target region only, grouped by type
            # Standard: {model_name: {"Input tokens": sku, "Output tokens": sku}}
            standard_products = {}
            # Cross-Region: {model_name: {"Text Input Tokens": sku, "Text Output Tokens": sku}}
            cross_region_products = {}
            # Newer Bedrock Marketplace products use service_tier/tokenType
            # instead of feature/inferenceType. Keyed by (model, profile scope).
            modern_products = {}
            # One usagetype per model name, used to identify models whose
            # display name has no mapping (see _map_price_list_model).
            usagetypes: Dict[str, List[str]] = {}

            for product_id, product in products.items():
                attrs = product.get("attributes", {})

                # Only process products for our region
                if attrs.get("regionCode") != target_region:
                    continue

                model = attrs.get("model")
                inference_type = attrs.get("inferenceType")
                usagetype = attrs.get("usagetype", "")
                service_tier = attrs.get("service_tier", "")
                token_type = attrs.get("tokenType")

                if not model:
                    continue
                usagetypes.setdefault(model, []).append(usagetype)

                # Marketplace-backed Bedrock models (for example Grok 4.6)
                # expose Standard dimensions through these newer attributes.
                if service_tier in ("standard", "global-standard") and (
                    token_type or inference_type
                ):
                    canonical_type = self._MODERN_TOKEN_TYPES.get(
                        token_type
                        or re.sub(r"\s+global$", "", inference_type, flags=re.I)
                    )
                    if canonical_type:
                        scope = "global" if service_tier == "global-standard" else "geo"
                        modern_products.setdefault((model, scope), {})[
                            canonical_type
                        ] = product_id
                    continue

                if not inference_type or self._is_surcharge_usagetype(usagetype):
                    continue

                if "cross-region-global" in usagetype:
                    # Cross-Region inference product
                    if inference_type in ("Text Input Tokens", "Text Output Tokens"):
                        cross_region_products.setdefault(model, {})[inference_type] = (
                            product_id
                        )
                elif attrs.get("feature") == "On-demand Inference":
                    # Standard on-demand product
                    if inference_type in (
                        "Input tokens",
                        "Output tokens",
                        "Prompt cache read input tokens",
                        "Prompt cache write input tokens",
                    ):
                        standard_products.setdefault(model, {})[inference_type] = (
                            product_id
                        )

            # Extract Standard pricing
            unmatched_standard = []
            for model, type_map in standard_products.items():
                input_id = type_map.get("Input tokens")
                output_id = type_map.get("Output tokens")
                if not input_id or not output_id:
                    continue

                input_price = self._extract_price_from_terms(terms, input_id)
                output_price = self._extract_price_from_terms(terms, output_id)

                if input_price is not None and output_price is not None:
                    model_id = self._map_price_list_model(
                        model, usagetypes.get(model, [])
                    )
                    if model_id:
                        row = {
                            "model_id": model_id,
                            "region": target_region,
                            "input_price_per_token": input_price,
                            "output_price_per_token": output_price,
                        }
                        self._add_cache_prices(
                            row,
                            terms,
                            type_map.get("Prompt cache read input tokens"),
                            type_map.get("Prompt cache write input tokens"),
                        )
                        pricing_data.append(row)
                    else:
                        unmatched_standard.append(model)

            # Extract Cross-Region pricing
            # Legacy dimensions do not identify Global versus Geo explicitly,
            # so retain their established geographic-prefix behavior.
            from app.services.bedrock import BedrockClient

            geo_prefix = BedrockClient.get_geo_prefix(target_region)

            unmatched_cross_region = []
            for model, type_map in cross_region_products.items():
                input_id = type_map.get("Text Input Tokens")
                output_id = type_map.get("Text Output Tokens")
                if not input_id or not output_id:
                    continue

                input_price = self._extract_price_from_terms(terms, input_id)
                output_price = self._extract_price_from_terms(terms, output_id)

                if input_price is not None and output_price is not None:
                    base_model_id = self._map_price_list_model(
                        model, usagetypes.get(model, [])
                    )
                    if base_model_id:
                        pricing_data.append(
                            {
                                "model_id": f"{geo_prefix}.{base_model_id}",
                                "region": target_region,
                                "input_price_per_token": input_price,
                                "output_price_per_token": output_price,
                            }
                        )
                    else:
                        unmatched_cross_region.append(model)

            # Extract modern Standard-tier profile pricing. Unlike the legacy
            # attributes above, service_tier explicitly distinguishes Global
            # CRIS from Geo CRIS, so preserve that distinction in the model ID.
            unmatched_modern = []
            priced_base_ids = {d["model_id"] for d in pricing_data}
            for (model, scope), type_map in modern_products.items():
                input_id = type_map.get("input")
                output_id = type_map.get("output")
                if not input_id or not output_id:
                    continue

                input_price = self._extract_price_from_terms(terms, input_id)
                output_price = self._extract_price_from_terms(terms, output_id)

                if input_price is not None and output_price is not None:
                    base_model_id = self._map_price_list_model(
                        model, usagetypes.get(model, [])
                    )
                    if base_model_id:
                        prefix = "global" if scope == "global" else geo_prefix
                        model_ids = [f"{prefix}.{base_model_id}"]
                        # "standard" (non-global) rows are the Region's own
                        # rate. Models served only in-Region (e.g. Qwen3 Next)
                        # have no geo profile, so the prefixed row is pruned
                        # by cleanup_stale_cross_region_entries; keep a base
                        # row unless a legacy on-demand row already priced it.
                        if scope != "global" and base_model_id not in priced_base_ids:
                            model_ids.append(base_model_id)
                        for model_id in model_ids:
                            row = {
                                "model_id": model_id,
                                "region": target_region,
                                "input_price_per_token": input_price,
                                "output_price_per_token": output_price,
                            }
                            self._add_cache_prices(
                                row,
                                terms,
                                type_map.get("cache_read"),
                                type_map.get("cache_write"),
                            )
                            pricing_data.append(row)
                    else:
                        unmatched_modern.append(model)

            if unmatched_standard:
                logger.warning(
                    f"Unmatched standard model names from API (no mapping): {unmatched_standard}"
                )
            if unmatched_cross_region:
                logger.warning(
                    f"Unmatched cross-region model names from API (no mapping): {unmatched_cross_region}"
                )
            if unmatched_modern:
                logger.warning(
                    f"Unmatched modern model names from API (no mapping): {unmatched_modern}"
                )

        standard_count = len(
            [
                d
                for d in pricing_data
                if d["model_id"] == self._strip_prefix(d["model_id"])
            ]
        )
        cross_region_count = len(
            [
                d
                for d in pricing_data
                if d["model_id"] != self._strip_prefix(d["model_id"])
            ]
        )
        logger.info(
            f"Fetched {len(pricing_data)} pricing records from AWS Price List API "
            f"for region {target_region} (standard: {standard_count}, cross-region: {cross_region_count})"
        )
        return pricing_data

    _USAGETYPE_MODEL_ID = re.compile(
        r"^[A-Z0-9]+-([a-z0-9-]+\.[a-z0-9][a-z0-9.:-]*?)-(?:mantle-)?(?:input|output)-tokens"
    )

    def _map_price_list_model(
        self, model_name: str, usagetypes: List[str]
    ) -> Optional[str]:
        """Map a Price List ``model`` attribute to a Bedrock model ID.

        Display names are matched first. Newer rows often use a name with no
        mapping ("Devstral", "Minimax M2.1") while their usagetype embeds the
        model ID itself ("USW2-mistral.devstral-2-123b-input-tokens"). That ID
        is used only when Bedrock lists it, so a usagetype is never guessed
        into an ID that does not exist.
        """
        model_id = self._map_model_name_to_id(model_name)
        if model_id:
            return model_id
        known = None
        for usagetype in usagetypes:
            match = self._USAGETYPE_MODEL_ID.match(usagetype or "")
            if not match:
                continue
            if known is None:
                known = self._known_bedrock_model_ids()
            if match.group(1) in known:
                return match.group(1)
        return None

    def _known_bedrock_model_ids(self) -> Set[str]:
        known = set(self._dynamic_mapping_cache.values())
        try:
            from app.services.bedrock import BedrockClient

            cache = BedrockClient.get_instance()._profile_cache
            known |= set(cache._local_fm) | set(cache._fallback_fm)
        except Exception:
            pass
        return known

    @staticmethod
    def _strip_prefix(model_id: str) -> str:
        """Strip cross-region geographic prefix from a model ID to get the base ID."""
        for pfx in ("global.", "us.", "eu.", "apac.", "au.", "ca.", "jp."):
            if model_id.startswith(pfx):
                return model_id[len(pfx) :]
        return model_id

    # AWS region code → display name used in the pricing JSON
    _REGION_DISPLAY_NAMES = {
        "us-east-1": "US East (N. Virginia)",
        "us-east-2": "US East (Ohio)",
        "us-west-1": "US West (N. California)",
        "us-west-2": "US West (Oregon)",
        "ca-central-1": "Canada (Central)",
        "ca-west-1": "Canada West (Calgary)",
        "eu-central-1": "Europe (Frankfurt)",
        "eu-west-1": "Europe (Ireland)",
        "eu-west-2": "Europe (London)",
        "eu-west-3": "Europe (Paris)",
        "eu-north-1": "Europe (Stockholm)",
        "eu-central-2": "Europe (Zurich)",
        "ap-south-1": "Asia Pacific (Mumbai)",
        "ap-northeast-1": "Asia Pacific (Tokyo)",
        "ap-northeast-2": "Asia Pacific (Seoul)",
        "ap-northeast-3": "Asia Pacific (Osaka)",
        "ap-southeast-1": "Asia Pacific (Singapore)",
        "ap-southeast-2": "Asia Pacific (Sydney)",
        "ap-southeast-3": "Asia Pacific (Jakarta)",
        "sa-east-1": "South America (Sao Paulo)",
    }

    # Public JSON endpoints for Bedrock pricing (keyed by hash).
    # Different providers use different datasets:
    #   - "bedrockfoundationmodels" for Anthropic Claude models
    #   - "bedrock" for all other providers (Amazon, Meta, Mistral, etc.)
    _PRICING_JSON_URLS = {
        "bedrockfoundationmodels": (
            "https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps"
            "/bedrockfoundationmodels/USD/current/bedrockfoundationmodels.json"
        ),
        "bedrock": (
            "https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps"
            "/bedrock/USD/current/bedrock.json"
        ),
    }

    async def _scrape_aws_pricing_page(self) -> List[Dict]:
        """
        Extract model pricing from the AWS Bedrock pricing page.

        No browser needed.  The approach combines two public data sources:

        1. **Static HTML** from ``https://aws.amazon.com/bedrock/pricing/``
           Each provider section contains ``data-pricing-markup`` attributes
           with embedded HTML table templates.  Each ``<td>`` cell referencing
           a price uses the pattern ``{priceOf!path!HASH[!*!1000][!opt]}``.

        2. **JSON pricing endpoints** at ``b0.p.awsstatic.com``:
           - ``bedrockfoundationmodels.json`` — Anthropic Claude models.
             Values are per-1M-token prices (e.g. ``3.0``).
           - ``bedrock.json`` — all other providers.
             Values are per-1000-token prices; the markup ref includes a
             ``!*!1000`` multiplier to convert to per-1M-token.

        Only On-Demand text-inference sections are processed (headers must
        contain "input token" and "output token").  Reserved Tier, training,
        image generation, and embedding sections are skipped.

        Cross-region sections are identified by heading:
          - "Global Cross-region" → ``global.`` prefix
          - "Geo" / "In-region"  → geo prefix (e.g. ``us.``)
          - No heading            → base model ID (standard on-demand)

        Returns:
            List of pricing dictionaries for all mapped models found.
        """
        from app.services.bedrock import BedrockClient

        settings = get_settings()
        target_region = settings.AWS_REGION
        geo_prefix = BedrockClient.get_geo_prefix(target_region)

        region_display = self._REGION_DISPLAY_NAMES.get(target_region)
        if not region_display:
            logger.warning(
                f"No display name mapping for region {target_region}, "
                f"cannot look up pricing JSON"
            )
            return []

        # Fetch HTML + both pricing JSON endpoints concurrently
        async with httpx.AsyncClient(timeout=30.0) as client:
            html_resp, fm_resp, bk_resp = await asyncio.gather(
                client.get("https://aws.amazon.com/bedrock/pricing/"),
                client.get(self._PRICING_JSON_URLS["bedrockfoundationmodels"]),
                client.get(self._PRICING_JSON_URLS["bedrock"]),
            )
            html_resp.raise_for_status()
            fm_resp.raise_for_status()
            bk_resp.raise_for_status()

        html = html_resp.text

        # Build per-dataset hash→price lookups for the target region
        price_tables: Dict[str, dict] = {}
        for label, resp in [("bedrockfoundationmodels", fm_resp), ("bedrock", bk_resp)]:
            region_data = resp.json().get("regions", {}).get(region_display, {})
            price_tables[label] = region_data
            logger.info(
                f"Loaded {len(region_data)} price entries for '{region_display}' "
                f"from {label}.json"
            )

        # Decode all data-pricing-markup sections
        raw_markups = re.findall(r'data-pricing-markup="([^"]*)"', html)
        decoded_markups = []
        for m in raw_markups:
            decoded_markups.append(
                m.replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&amp;", "&")
                .replace("&quot;", '"')
            )

        # Filter: only On-Demand text-inference sections
        th_pattern = re.compile(r"<th[^>]*>(?:<[^>]*>)*([^<]*)")
        token_markups = []
        for markup in decoded_markups:
            ths = " ".join(t.strip().lower() for t in th_pattern.findall(markup))
            if "input token" in ths and "output token" in ths:
                if (
                    "per hour" not in ths
                    and "commitment" not in ths
                    and "train" not in ths
                ):
                    token_markups.append(markup)

        logger.info(
            f"Found {len(token_markups)} On-Demand text-inference markup sections "
            f"(out of {len(decoded_markups)} total)"
        )

        row_pattern = re.compile(r"<tr>\s*<td>([^<{]+?)</td>((?:\s*<td>[^<]*</td>)+)")
        cell_pattern = re.compile(r"<td>([^<]*)</td>")
        # Exact <th> only — th_pattern above also matches <thead>.
        header_pattern = re.compile(r"<th(?:\s[^>]*)?>(?:<[^>]*>)*([^<]*)")

        def resolve(cell: str) -> Optional[Decimal]:
            """Resolve a ``{priceOf!...}`` cell to $/1M tokens (None if N/A)."""
            ref = re.fullmatch(r"\s*\{priceOf!([^}]+)\}\s*", cell)
            if not ref:
                return None
            ds, price_hash, mult = self._parse_token_ref(ref.group(1))
            entry = price_tables.get(ds, {}).get(price_hash)
            return Decimal(entry["price"]) * mult if entry else None

        # Collect results, dedup by model_id (first occurrence wins)
        seen_model_ids: Set[str] = set()
        pricing_data: List[Dict] = []
        unmapped_names: Set[str] = set()
        # model_id → long-context rates ($/1M) from "<Model> - Long Context" rows
        long_rows: Dict[str, Dict[str, Optional[Decimal]]] = {}

        for markup in token_markups:
            # Determine prefix from heading
            heading = markup[:200].lower()
            if "global cross-region" in heading:
                prefix = "global."
            elif "geo" in heading or "in-region" in heading:
                prefix = f"{geo_prefix}."
            else:
                prefix = ""

            headers = [t.strip().lower() for t in header_pattern.findall(markup)]
            columns = self._price_columns(headers)

            for match in row_pattern.finditer(markup):
                model_name = match.group(1).strip().rstrip("*").strip()
                cells = cell_pattern.findall(match.group(2))

                # Skip non-model rows and variants
                if model_name == "N/A":
                    continue
                lowered = model_name.lower()
                if "(preview)" in lowered or "latency optimized" in lowered:
                    continue
                is_long = bool(re.search(r"\s-\s*long context$", lowered))
                if is_long:
                    model_name = re.sub(
                        r"\s*-\s*long context$", "", model_name, flags=re.IGNORECASE
                    )

                # Header layout unknown (e.g. grouped headers): fall back to the
                # positional input | output convention and skip cache read.
                row_columns = (
                    columns
                    if len(headers) == len(cells) + 1
                    else {"input": 0, "output": 1}
                )

                def cell(kind: str) -> Optional[Decimal]:
                    idx = row_columns.get(kind)
                    return (
                        resolve(cells[idx])
                        if idx is not None and idx < len(cells)
                        else None
                    )

                input_per_1m, output_per_1m = cell("input"), cell("output")
                if input_per_1m is None or output_per_1m is None:
                    continue
                cache_read_per_1m = cell("cache_read")

                base_model_id = self._map_model_name_to_id(model_name)
                if not base_model_id:
                    unmapped_names.add(model_name)
                    continue

                model_id = f"{prefix}{base_model_id}"
                if is_long:
                    long_rows.setdefault(
                        model_id,
                        {
                            "input": input_per_1m,
                            "output": output_per_1m,
                            "cache_read": cache_read_per_1m,
                        },
                    )
                    continue

                if model_id in seen_model_ids:
                    continue
                seen_model_ids.add(model_id)

                row = {
                    "model_id": model_id,
                    "region": target_region,
                    "input_price_per_token": input_per_1m / 1_000_000,
                    "output_price_per_token": output_per_1m / 1_000_000,
                }
                if cache_read_per_1m is not None:
                    row["cached_input_price_per_token"] = cache_read_per_1m / 1_000_000
                pricing_data.append(row)

        for row in pricing_data:
            long_rates = long_rows.pop(row["model_id"], None)
            if long_rates is None:
                continue
            threshold = self._LONG_CONTEXT_THRESHOLDS.get(
                self._strip_prefix(row["model_id"])
            )
            if threshold is None:
                logger.warning(
                    f"AWS lists long-context rates for {row['model_id']} but its "
                    "token threshold is unknown; billing it at standard rates"
                )
                continue
            row["long_context_threshold"] = threshold
            row["long_input_price_per_token"] = long_rates["input"] / 1_000_000
            row["long_output_price_per_token"] = long_rates["output"] / 1_000_000
            if long_rates["cache_read"] is not None:
                row["long_cached_input_price_per_token"] = (
                    long_rates["cache_read"] / 1_000_000
                )
        if long_rows:
            logger.warning(
                f"Long-context rows without a standard row: {sorted(long_rows)}"
            )

        if unmapped_names:
            logger.warning(
                f"Unmatched model names from AWS scraper (no mapping): "
                f"{sorted(unmapped_names)}"
            )

        # Filter scraped entries against the profile cache so that pricing
        # stays consistent with the "Select model from Bedrock" list
        # (get_all_available_models).  Any cross-region model_id (has a geo
        # prefix like "us.", "global.", etc.) that is NOT in the profile
        # cache is dropped — it cannot actually be invoked from this region.
        try:
            profile_ids = BedrockClient.get_instance()._profile_cache._local_profile_ids
            if profile_ids:
                before = len(pricing_data)
                pricing_data = [
                    d
                    for d in pricing_data
                    if d["model_id"]
                    == self._strip_prefix(d["model_id"])  # no prefix → keep
                    or d["model_id"] in profile_ids  # prefix + in cache → keep
                ]
                filtered = before - len(pricing_data)
                if filtered:
                    logger.info(
                        f"Filtered {filtered} scraped cross-region pricing entries "
                        f"not in profile cache for {target_region}"
                    )
        except Exception:
            # Profile cache may not be initialized yet (first startup);
            # keep all entries and let the next scheduled run clean up.
            pass

        global_count = sum(
            1 for d in pricing_data if d["model_id"].startswith("global.")
        )
        geo_count = sum(
            1 for d in pricing_data if d["model_id"].startswith(f"{geo_prefix}.")
        )
        standard_count = len(pricing_data) - global_count - geo_count
        logger.info(
            f"Extracted {len(pricing_data)} pricing records from static HTML+JSON "
            f"(standard: {standard_count}, global: {global_count}, geo: {geo_count}) "
            f"for region {target_region}"
        )

        # OpenAI (mantle) models live in a separate plain-text table on the
        # same page — not in the data-pricing-markup sections handled above.
        # Fully additive: appends per-region rows without touching anything above.
        try:
            mantle_pricing = self._scrape_openai_text_pricing(html)
            if mantle_pricing:
                pricing_data.extend(mantle_pricing)
                logger.info(
                    f"Extracted {len(mantle_pricing)} OpenAI (mantle) pricing records "
                    f"from the plain-text pricing table"
                )
        except Exception as e:
            logger.warning(f"Failed to parse OpenAI (mantle) pricing table: {e}")

        return pricing_data

    def _scrape_openai_text_pricing(self, html: str) -> List[Dict]:
        """Parse the OpenAI (mantle) plain-text pricing table.

        These models are served by AWS mantle and do not appear in the
        ``data-pricing-markup`` sections or the Price List API.  On the pricing
        page they sit in an ordinary ``<table>``; since the GPT-5.6 launch the
        table has five columns::

            OpenAI models | input | cache write | cache read | output   (per 1M)

        where "cache write" is "-" for models without an explicit write price
        (GPT-5.5/5.4).  Older 4-column rows (no cache-write column) still appear
        further down the page and are parsed for backward compatibility.

        Prices are identical across the model's regions, so rather than parse the
        per-region table headers we map each display name via
        ``mantle_pricing_name_to_id`` (normalized against the live registry, so
        discovered models match without a hand-maintained name table) and write
        one row per region from the registry — keeping the pricing region keys
        exactly aligned with ``resolve_mantle_region`` (used by calculate_cost)
        so every model in the list can always look up a price.

        The cache-read price is stored in ``cached_input_price_per_token`` (the
        same column Gemini's implicit cache uses).  The cache-write price has no
        DB column.  Catalogued GPT IDs (``openai_gpt_catalog``) are billed from
        their model-card rates and ignore these rows; the rows only price
        Mantle models the catalog does not yet know (writes at input × 1.25).
        """
        row_re = re.compile(r"<tr>\s*(.*?)\s*</tr>", re.IGNORECASE | re.DOTALL)
        cell_re = re.compile(r"<td>\s*(.*?)\s*</td>", re.IGNORECASE | re.DOTALL)
        # "$ 5.50" / "$5.00" / "$3.125&nbsp;" — space and trailing entities vary.
        money_re = re.compile(r"\$\s*([\d.]+)")

        registry = get_mantle_model_regions()

        # Dedup: display names repeat across the per-region tables, but the prices
        # are identical, so the first occurrence per model is authoritative.
        seen_names: Set[str] = set()
        pricing_data: List[Dict] = []

        for row_match in row_re.finditer(html):
            # Cheap pre-filter before cell extraction: mantle model display
            # names all carry a version digit-dot pattern ("GPT-5.6 Sol").
            if not re.search(r"\d\.\d", row_match.group(1)):
                continue
            cells = [c.strip() for c in cell_re.findall(row_match.group(1))]
            if len(cells) not in (4, 5):
                continue
            display_name = cells[0]
            if display_name in seen_names:
                continue
            seen_names.add(display_name)
            model_id = mantle_pricing_name_to_id(display_name)
            if not model_id:
                if display_name.startswith("GPT-"):
                    # OpenAI-looking row the registry doesn't know — likely a
                    # brand-new launch discovery hasn't picked up yet.  Loud so
                    # operators see it.
                    logger.warning(
                        f"OpenAI pricing row '{display_name}' has no matching "
                        f"mantle registry entry; skipping (not yet discovered?)"
                    )
                continue

            # 5-column rows (since GPT-5.6) insert a cache-write cell after the
            # input price; it has no DB column (calculate_cost bills writes at
            # input × 1.25, matching the published prices), so drop it and both
            # layouts reduce to: input | cache read | output.
            if len(cells) == 5:
                cells.pop(2)
            input_m, cached_m, output_m = (money_re.search(c) for c in cells[1:])
            if not (input_m and cached_m and output_m):
                continue

            input_per_1m = Decimal(input_m.group(1))
            cached_per_1m = Decimal(cached_m.group(1))
            output_per_1m = Decimal(output_m.group(1))

            # Write one row per region the model can be invoked in, keyed by the
            # same region resolve_mantle_region() will produce at billing time.
            for region in registry.get(model_id, []):
                pricing_data.append(
                    {
                        "model_id": model_id,
                        "region": region,
                        "input_price_per_token": input_per_1m / 1_000_000,
                        "output_price_per_token": output_per_1m / 1_000_000,
                        "cached_input_price_per_token": cached_per_1m / 1_000_000,
                    }
                )

        return pricing_data

    # Model cards state the threshold; the pricing page only labels the row
    # "<Model> - Long Context". Keyed by base model ID.
    _LONG_CONTEXT_THRESHOLDS: Dict[str, int] = {
        # model-card-anthropic-claude-haiku-5-5: "Prompts that exceed 100,000
        # tokens are billed at higher rates for input, output, and cache".
        "anthropic.claude-haiku-5-5": 100_000,
    }

    @staticmethod
    def _price_columns(headers: List[str]) -> Dict[str, int]:
        """Map price kinds to cell indexes (headers[0] is the model column)."""
        columns: Dict[str, int] = {}
        for idx, header in enumerate(headers[1:]):
            if "batch" in header:
                continue
            if "cache read" in header:
                columns.setdefault("cache_read", idx)
            elif "cache" in header:
                continue
            elif "input token" in header:
                columns.setdefault("input", idx)
            elif "output token" in header:
                columns.setdefault("output", idx)
        columns.setdefault("input", 0)
        columns.setdefault("output", 1)
        return columns

    @staticmethod
    def _parse_token_ref(token_ref: str) -> Tuple[str, str, int]:
        """
        Parse a ``{priceOf!...}`` token reference into its components.

        Token refs come in two flavours:

        1. ``bedrockfoundationmodels/bedrockfoundationmodels!HASH[!opt]``
           JSON values are already per-1M-token → multiplier = 1

        2. ``bedrock/bedrock!HASH[!*!1000][!opt]``
           JSON values are per-1000-token → multiplier = 1000

        Returns:
            Tuple of (dataset_key, hash_key, multiplier).
            ``dataset_key`` is ``"bedrockfoundationmodels"`` or ``"bedrock"``.
        """
        parts = token_ref.split("!")
        # parts[0] = "bedrock/bedrock" or "bedrockfoundationmodels/bedrockfoundationmodels"
        # parts[1] = HASH
        # parts[2..] = optional modifiers ("*", "1000", "opt")
        dataset = parts[0].split("/")[0] if "/" in parts[0] else parts[0]
        hash_key = parts[1] if len(parts) >= 2 else token_ref
        multiplier = 1000 if "*" in parts[2:] and "1000" in parts[2:] else 1
        return dataset, hash_key, multiplier

    async def _save_pricing_data(self, pricing_data: List[Dict], source: str) -> int:
        """
        Save pricing data to database.

        Args:
            pricing_data: List of pricing dictionaries
            source: Source of the data ('api' or 'scraper')

        Returns:
            Number of records updated
        """
        updated_count = 0
        now = datetime.utcnow()

        for data in pricing_data:
            try:
                # Check if record exists
                result = await self.db.execute(
                    select(ModelPricing).where(
                        ModelPricing.model_id == data["model_id"],
                        ModelPricing.region == data["region"],
                    )
                )
                existing = result.scalar_one_or_none()

                # Optional cached-input price (OpenAI mantle / Gemini-style rows).
                # Bedrock API/scraper rows omit this key → column left untouched.
                cached_price = data.get("cached_input_price_per_token")

                if existing:
                    # Update existing record
                    existing.input_price_per_token = data["input_price_per_token"]
                    existing.output_price_per_token = data["output_price_per_token"]
                    if cached_price is not None and hasattr(
                        existing, "cached_input_price_per_token"
                    ):
                        existing.cached_input_price_per_token = cached_price
                    existing.apply_source_rates(data)
                    existing.source = source
                    existing.last_updated = now
                else:
                    # Create new record
                    kwargs = dict(
                        model_id=data["model_id"],
                        region=data["region"],
                        input_price_per_token=data["input_price_per_token"],
                        output_price_per_token=data["output_price_per_token"],
                        currency="USD",
                        source=source,
                        last_updated=now,
                        created_at=now,
                    )
                    if cached_price is not None and hasattr(
                        ModelPricing, "cached_input_price_per_token"
                    ):
                        kwargs["cached_input_price_per_token"] = cached_price
                    new_pricing = ModelPricing(**kwargs)
                    new_pricing.apply_source_rates(data)
                    self.db.add(new_pricing)

                updated_count += 1
            except Exception as e:
                logger.error(f"Failed to save pricing for {data.get('model_id')}: {e}")

        await self.db.commit()
        return updated_count

    @staticmethod
    def _build_dynamic_mapping() -> Dict[str, str]:
        """
        Build modelName → modelId mapping dynamically from Bedrock list_foundation_models.
        This auto-discovers new models without manual maintenance.
        Falls back to empty dict if API call fails.
        """
        try:
            import boto3

            client = boto3.client("bedrock", region_name="us-east-1")
            resp = client.list_foundation_models()
            mapping = {}
            for m in resp.get("modelSummaries", []):
                model_id = m.get("modelId", "")
                model_name = m.get("modelName", "")
                if model_id and model_name:
                    # Strip capacity suffix (e.g. "nova-pro-v1:0:300k" → "nova-pro-v1:0")
                    # Capacity variants share the same pricing as the base model
                    parts = model_id.split(":")
                    if len(parts) == 3:
                        model_id = ":".join(parts[:2])
                    mapping[model_name] = model_id
            logger.info(
                f"Dynamic model mapping built: {len(mapping)} entries from Bedrock API"
            )
            return mapping
        except Exception as e:
            logger.warning(
                f"Failed to build dynamic model mapping from Bedrock API: {e}"
            )
            return {}

    # Class-level cache for dynamic mapping (refreshed each pricing update cycle)
    _dynamic_mapping_cache: Dict[str, str] = {}

    def _map_model_name_to_id(self, model_name: str) -> Optional[str]:
        """
        Map AWS model name to Bedrock model ID.

        First tries dynamic mapping built from Bedrock list_foundation_models API
        (auto-discovers new models). Falls back to static mapping for models
        where the pricing page name differs from the API modelName.

        Args:
            model_name: Model name from AWS pricing page (e.g., "GLM 5")

        Returns:
            Bedrock model ID or None if not recognized
        """
        # 1. Try dynamic mapping first (auto-discovered from Bedrock API)
        if self._dynamic_mapping_cache:
            if model_name in self._dynamic_mapping_cache:
                return self._dynamic_mapping_cache[model_name]

        # 2. Static mapping fallback — covers cases where the pricing page name
        #    differs from modelName in the Bedrock API (e.g. "Claude 3 Haiku" vs
        #    "Claude 3 Haiku (200K)"), or for cross-region prefix variants.
        model_mapping = {
            # ── Anthropic Claude ──────────────────────────────────
            # Claude 5.x
            "Claude Sonnet 5": "anthropic.claude-sonnet-5-v1",
            "Claude Fable 5": "anthropic.claude-fable-5-v1",
            "Claude Mythos 5": "anthropic.claude-mythos-5-v1",
            # Claude 4.x
            "Claude Opus 4.8": "anthropic.claude-opus-4-8-v1",
            "Claude Opus 4.7": "anthropic.claude-opus-4-7-v1",
            "Claude Opus 4.6": "anthropic.claude-opus-4-6-v1",
            "Claude Sonnet 4.6": "anthropic.claude-sonnet-4-6",
            "Claude Haiku 4.5": "anthropic.claude-haiku-4-5-20251001-v1:0",
            "Claude 4.5 Haiku": "anthropic.claude-haiku-4-5-20251001-v1:0",
            "Claude Sonnet 4.5": "anthropic.claude-sonnet-4-5-20250929-v1:0",
            "Claude Opus 4.5": "anthropic.claude-opus-4-5-20251101-v1:0",
            "Claude Opus 4.1": "anthropic.claude-opus-4-1-20250805-v1:0",
            "Claude Sonnet 4": "anthropic.claude-sonnet-4-20250514-v1:0",
            "Claude Opus 4": "anthropic.claude-opus-4-20250514-v1:0",
            # Claude 3.x
            "Claude 3.7 Sonnet": "anthropic.claude-3-7-sonnet-20250219-v1:0",
            "Claude 3.5 Haiku": "anthropic.claude-3-5-haiku-20241022-v1:0",
            "Claude 3.5 Sonnet": "anthropic.claude-3-5-sonnet-20241022-v2:0",
            "Claude 3.5 Sonnet v1": "anthropic.claude-3-5-sonnet-20240620-v1:0",
            "Claude 3.5 Sonnet v2": "anthropic.claude-3-5-sonnet-20241022-v2:0",
            # Claude 3
            "Claude 3 Haiku": "anthropic.claude-3-haiku-20240307-v1:0",
            "Claude 3 Sonnet": "anthropic.claude-3-sonnet-20240229-v1:0",
            "Claude 3 Opus": "anthropic.claude-3-opus-20240229-v1:0",
            # Claude 2 (legacy)
            "Claude 2.1": "anthropic.claude-v2:1",
            "Claude 2.0": "anthropic.claude-v2",
            "Claude Instant": "anthropic.claude-instant-v1",
            # ── AI21 Labs ─────────────────────────────────────────
            "Jamba 1.5 Large": "ai21.jamba-1-5-large-v1:0",
            "Jamba 1.5 Mini": "ai21.jamba-1-5-mini-v1:0",
            "Jamba-Instruct": "ai21.jamba-instruct-v1:0",
            "Jurassic-2 Mid": "ai21.j2-mid-v1",
            "Jurassic-2 Ultra": "ai21.j2-ultra-v1",
            # ── Amazon Nova ───────────────────────────────────────
            # Names as they appear on the pricing page (with "Amazon" prefix)
            "Amazon Nova 2 Lite": "amazon.nova-2-lite-v1:0",
            "Amazon Nova 2.0 Lite": "amazon.nova-2-lite-v1:0",
            "Amazon Nova Micro": "amazon.nova-micro-v1:0",
            "Amazon Nova Lite": "amazon.nova-lite-v1:0",
            "Amazon Nova Pro": "amazon.nova-pro-v1:0",
            "Amazon Nova Premier": "amazon.nova-premier-v1:0",
            # Names as they appear in the AWS Price List API (without "Amazon")
            "Nova Pro": "amazon.nova-pro-v1:0",
            "Nova Lite": "amazon.nova-lite-v1:0",
            "Nova Micro": "amazon.nova-micro-v1:0",
            "Nova Premier": "amazon.nova-premier-v1:0",
            "Nova Sonic 2.0": "amazon.nova-2-sonic-v1:0",
            "Nova 2.0 Lite": "amazon.nova-2-lite-v1:0",
            "Nova 2.0 Pro": "amazon.nova-2-pro-v1:0",
            "Nova 2.0 Omni": "amazon.nova-2-omni-v1:0",
            # ── Amazon Titan ──────────────────────────────────────
            "Amazon Titan Text Premier": "amazon.titan-text-premier-v1:0",
            "Amazon Titan Text Lite": "amazon.titan-text-lite-v1",
            "Amazon Titan Text Express": "amazon.titan-text-express-v1",
            # ── Cohere ────────────────────────────────────────────
            "Command R+": "cohere.command-r-plus-v1:0",
            "Command R": "cohere.command-r-v1:0",
            "Embed 3 English": "cohere.embed-english-v3",
            "Embed 3 Multilingual": "cohere.embed-multilingual-v3",
            # ── DeepSeek ──────────────────────────────────────────
            "DeepSeek-R1": "deepseek.r1-v1:0",
            "DeepSeek-V3.1": "deepseek.v3-v1:0",
            "DeepSeek V3.1": "deepseek.v3-v1:0",
            "DeepSeek v3.1": "deepseek.v3-v1:0",
            "DeepSeek v3.2": "deepseek.v3.2",
            "R1": "deepseek.r1-v1:0",
            # ── Meta Llama ────────────────────────────────────────
            # Pricing page uses "Instruct (XB)" format
            "Llama 4 Maverick 17B": "meta.llama4-maverick-17b-instruct-v1:0",
            "Llama 4 Scout 17B": "meta.llama4-scout-17b-instruct-v1:0",
            "Llama 3.3 Instruct (70B)": "meta.llama3-3-70b-instruct-v1:0",
            "Llama 3.3 70B": "meta.llama3-3-70b-instruct-v1:0",
            "Llama 3.2 Instruct (90B)": "meta.llama3-2-90b-instruct-v1:0",
            "Llama 3.2 Instruct (11B)": "meta.llama3-2-11b-instruct-v1:0",
            "Llama 3.2 Instruct (3B)": "meta.llama3-2-3b-instruct-v1:0",
            "Llama 3.2 Instruct (1B)": "meta.llama3-2-1b-instruct-v1:0",
            "Llama 3.2 90B": "meta.llama3-2-90b-instruct-v1:0",
            "Llama 3.2 11B": "meta.llama3-2-11b-instruct-v1:0",
            "Llama 3.2 3B": "meta.llama3-2-3b-instruct-v1:0",
            "Llama 3.2 1B": "meta.llama3-2-1b-instruct-v1:0",
            "Llama 3.1 Instruct (405B)": "meta.llama3-1-405b-instruct-v1:0",
            "Llama 3.1 Instruct (70B)": "meta.llama3-1-70b-instruct-v1:0",
            "Llama 3.1 Instruct (8B)": "meta.llama3-1-8b-instruct-v1:0",
            "Llama 3.1 405B": "meta.llama3-1-405b-instruct-v1:0",
            "Llama 3.1 70B": "meta.llama3-1-70b-instruct-v1:0",
            "Llama 3.1 8B": "meta.llama3-1-8b-instruct-v1:0",
            "Llama 3 Instruct (70B)": "meta.llama3-70b-instruct-v1:0",
            "Llama 3 Instruct (8B)": "meta.llama3-8b-instruct-v1:0",
            "Llama 3 70B": "meta.llama3-70b-instruct-v1:0",
            "Llama 3 8B": "meta.llama3-8b-instruct-v1:0",
            # ── Mistral AI ────────────────────────────────────────
            "Mistral 7B": "mistral.mistral-7b-instruct-v0:2",
            "Mixtral 8x7B": "mistral.mixtral-8x7b-instruct-v0:1",
            "Mixtral 8*7B": "mistral.mixtral-8x7b-instruct-v0:1",
            "Mistral Small (24.02)": "mistral.mistral-small-2402-v1:0",
            "Mistral Small": "mistral.mistral-small-2402-v1:0",
            "Mistral Large (24.02)": "mistral.mistral-large-2402-v1:0",
            "Mistral Large": "mistral.mistral-large-2402-v1:0",
            "Mistral Large 2 (24.07)": "mistral.mistral-large-2407-v1:0",
            "Mistral Large 2407": "mistral.mistral-large-2407-v1:0",
            "Mistral Large 3": "mistral.mistral-large-3-675b-instruct",
            "Pixtral Large (25.02)": "mistral.pixtral-large-2502-v1:0",
            "Pixtral Large 25.02": "mistral.pixtral-large-2502-v1:0",
            "Magistral Small 1.2": "mistral.magistral-small-2509",
            "Ministral 14B 3.0": "mistral.ministral-3-14b-instruct",
            "Ministral 8B 3.0": "mistral.ministral-3-8b-instruct",
            "Ministral 3B 3.0": "mistral.ministral-3-3b-instruct",
            "Voxtral Mini 1.0": "mistral.voxtral-mini-3b-2507",
            "Voxtral Small 1.0": "mistral.voxtral-small-24b-2507",
            # ── Google ──────────────────────────────────────────────
            "Gemma 3 4B": "google.gemma-3-4b-it",
            "Gemma 3 12B": "google.gemma-3-12b-it",
            # Bedrock serves 27B as "-it" (its display name says "PT").
            "Gemma 3 27B": "google.gemma-3-27b-it",
            # ── MiniMax AI ─────────────────────────────────────────
            "Minimax M2": "minimax.minimax-m2",
            # ── Moonshot AI ────────────────────────────────────────
            "Kimi K2 Thinking": "moonshot.kimi-k2-thinking",
            "Kimi K3.1 Pro - Highspeed": "moonshotai.kimi-k3.1",
            "moonshotai.kimi-k3.1": "moonshotai.kimi-k3.1",
            # ── NVIDIA ─────────────────────────────────────────────
            # Price List usagetypes: "Nano 2" = 9B v2, "Nano 2 VL" = 12B v2 VL.
            "NVIDIA Nemotron Nano 2": "nvidia.nemotron-nano-9b-v2",
            "NVIDIA Nemotron Nano 2 VL": "nvidia.nemotron-nano-12b-v2",
            "Nemotron Nano 3 30B": "nvidia.nemotron-nano-3-30b",
            # ── OpenAI / xAI inference profiles ───────────────────
            # New Marketplace-backed Price List rows use the model ID itself
            # in the `model` attribute instead of the Bedrock display name.
            "openai.gpt-6.2-astra": "openai.gpt-6.2-astra",
            "openai.gpt-6.1-sol": "openai.gpt-6.1-sol",
            "openai.gpt-6.1-terra": "openai.gpt-6.1-terra",
            "openai.gpt-6-sol": "openai.gpt-6-sol",
            "openai.gpt-6-luna": "openai.gpt-6-luna",
            "openai.gpt-6-astra": "openai.gpt-6-astra",
            "xai.grok-4.3": "xai.grok-4.3",
            "xai.grok-4.6": "xai.grok-4.6",
            "GPT-6.2 Astra": "openai.gpt-6.2-astra",
            "GPT-6.1 Sol": "openai.gpt-6.1-sol",
            "GPT-6.1 Terra": "openai.gpt-6.1-terra",
            "GPT-6 Sol": "openai.gpt-6-sol",
            "GPT-6 Luna": "openai.gpt-6-luna",
            "GPT-6 Astra": "openai.gpt-6-astra",
            "Grok 4.6": "xai.grok-4.6",
            # OpenAI gpt-oss on Bedrock
            "gpt-oss-20b": "openai.gpt-oss-20b-1:0",
            "gpt-oss-120b": "openai.gpt-oss-120b-1:0",
            "GPT OSS Safeguard 20B": "openai.gpt-oss-safeguard-20b",
            "GPT OSS Safeguard 120B": "openai.gpt-oss-safeguard-120b",
            # ── Qwen (Alibaba Cloud) ─────────────────────────────
            "Qwen3 32B": "qwen.qwen3-32b-v1:0",
            "Qwen3 235B A22B 2507": "qwen.qwen3-235b-a22b-2507-v1:0",
            "Qwen3 Coder 30B A3B": "qwen.qwen3-coder-30b-a3b-v1:0",
            "Qwen3 Coder 480B A35B": "qwen.qwen3-coder-480b-a35b-v1:0",
            "Qwen3 VL 235B A22B": "qwen.qwen3-vl-235b-a22b-v1:0",
            "Qwen3 Next 80B A3B": "qwen.qwen3-next-80b-a3b",
            # ── Writer ─────────────────────────────────────────────
            "Palmyra X4": "writer.palmyra-x4-v1:0",
            "Palmyra X5": "writer.palmyra-x5-v1:0",
            # ── Z AI ──────────────────────────────────────────────
            "GLM 5.3": "zai.glm-5.3",
            "zai.glm-5.3": "zai.glm-5.3",
            "GLM 5": "zai.glm-5",
            "GLM-5": "zai.glm-5",
            "GLM 4.7": "zai.glm-4.7",
            "GLM 4.7 Flash": "zai.glm-4.7-flash",
            "GLM-4.7": "zai.glm-4.7",
            "GLM-4.7 Flash": "zai.glm-4.7-flash",
        }

        return model_mapping.get(model_name)

    async def get_pricing(
        self, model_id: str, region: str | None = None
    ) -> Optional[Tuple[Decimal, Decimal]]:
        """Return (input, output) per-token prices; see :meth:`get_pricing_record`."""
        record = await self.get_pricing_record(model_id, region)
        if record is None:
            return None
        return (record.input_price_per_token, record.output_price_per_token)

    async def get_pricing_record(
        self, model_id: str, region: str | None = None
    ) -> Optional[ModelPricing]:
        """
        Get the pricing row for a model from database.

        Lookup order:
        1. Exact match on (model_id, region)
        2. If model_id has a cross-region prefix (us., eu., apac., etc.),
           fall back to base model (without prefix)

        Args:
            model_id: Model identifier (e.g. "meta.llama3-3-70b-instruct-v1:0",
                      "us.amazon.nova-pro-v1:0")
            region: AWS region (defaults to configured AWS_REGION)

        Returns:
            The matching ModelPricing row, or None
        """
        from app.services.bedrock import BedrockClient

        if region is None:
            region = get_settings().AWS_REGION

        # Try exact match first
        result = await self.db.execute(
            select(ModelPricing).where(
                ModelPricing.model_id == model_id, ModelPricing.region == region
            )
        )
        pricing = result.scalar_one_or_none()

        if pricing:
            return pricing

        # These model-card entries have profile-specific Global/Geo rates.
        # Falling back to the base model or another profile scope would return
        # a valid-looking but incorrect price, so keep the lookup fail-closed.
        if model_id in OFFICIAL_PROFILE_PRICING:
            logger.warning(
                f"Exact profile pricing not found for {model_id} in {region}; "
                "refusing cross-scope fallback"
            )
            return None

        # If model has a cross-region prefix, try fallbacks:
        # 1. Strip prefix → try base model ID (e.g. "anthropic.claude-opus-4-6-v1")
        # 2. Try with region's geo prefix (e.g. "global.X" → "us.X" in us-west-2)
        for prefix in BedrockClient.INFERENCE_PROFILE_PREFIXES:
            if model_id.startswith(prefix):
                base_model_id = model_id[len(prefix) :]

                # Fallback 1: try base model without any prefix
                result = await self.db.execute(
                    select(ModelPricing).where(
                        ModelPricing.model_id == base_model_id,
                        ModelPricing.region == region,
                    )
                )
                pricing = result.scalar_one_or_none()

                if pricing:
                    logger.info(
                        f"Cross-region pricing not found for {model_id}, "
                        f"using standard pricing for {base_model_id}"
                    )
                    return pricing

                # Fallback 2: try with the region's geo prefix
                # (e.g. "global.anthropic.X" → "us.anthropic.X" in us-west-2)
                geo_prefix = BedrockClient.get_geo_prefix(region)
                geo_model_id = f"{geo_prefix}.{base_model_id}"
                if geo_model_id != model_id:
                    result = await self.db.execute(
                        select(ModelPricing).where(
                            ModelPricing.model_id == geo_model_id,
                            ModelPricing.region == region,
                        )
                    )
                    pricing = result.scalar_one_or_none()

                    if pricing:
                        logger.info(
                            f"Cross-region pricing not found for {model_id}, "
                            f"using geo-specific pricing for {geo_model_id}"
                        )
                        return pricing

                break

        return None
