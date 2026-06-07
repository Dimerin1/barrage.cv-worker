"""
IPRoyal Reseller API service for auto-provisioning ISP proxies.

Wraps the IPRoyal Reseller API v1 to:
- Check ISP proxy availability by country
- Purchase dedicated ISP proxies (1 IP per user)
- Retrieve proxy credentials for an order

Base URL: https://apid.iproyal.com/v1/reseller
Auth: X-Access-Token header
"""

import logging
from typing import Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

BASE_URL = "https://apid.iproyal.com/v1/reseller"

# Map ISO country codes → IPRoyal location names
COUNTRY_MAP = {
    "de": "Germany", "us": "United States", "gb": "United Kingdom",
    "pl": "Poland", "fr": "France", "nl": "Netherlands", "at": "Austria",
    "ch": "Switzerland", "es": "Spain", "it": "Italy", "se": "Sweden",
    "ca": "Canada", "au": "Australia", "jp": "Japan", "br": "Brazil",
    "in": "India", "cz": "Czech Republic", "ro": "Romania", "hu": "Hungary",
    "be": "Belgium", "dk": "Denmark", "fi": "Finland", "no": "Norway",
    "ie": "Ireland", "pt": "Portugal", "ua": "Ukraine", "ru": "Russia",
}


class ProxyServiceError(Exception):
    """Raised when the IPRoyal API returns an error."""
    pass


class IPRoyalProxyService:
    """Async client for IPRoyal Reseller API."""

    def __init__(self):
        self._token = settings.iproyal_api_token
        if not self._token:
            logger.warning("IPRoyal API token not configured — ISP provisioning disabled")

    @property
    def _headers(self) -> dict:
        return {
            "X-Access-Token": self._token,
            "Content-Type": "application/json",
        }

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    async def get_products(self) -> list[dict]:
        """List available products (ISP, Datacenter, Residential, etc.)."""
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(f"{BASE_URL}/products", headers=self._headers)
            resp.raise_for_status()
            data = resp.json()
            # API wraps results in {"data": [...]}
            if isinstance(data, dict) and "data" in data:
                return data["data"]
            return data if isinstance(data, list) else []

    async def check_availability(self, country: str = "de") -> bool:
        """Check if ISP proxies are available for a given country."""
        try:
            products = await self.get_products()
            isp_product = self._find_isp_product(products)
            if not isp_product:
                return False
            country_name = COUNTRY_MAP.get(country.lower(), country)
            for loc in isp_product.get("locations", []):
                if loc["name"].lower() == country_name.lower():
                    return not loc.get("out_of_stock", False)
            return False
        except Exception as e:
            logger.error(f"Failed to check proxy availability: {e}")
            return False

    async def purchase_isp_proxy(
        self,
        country: str = "de",
        quantity: int = 1,
    ) -> dict:
        """
        Purchase ISP proxy(ies) for a specific country.

        Args:
            country: Country code (e.g., "de", "us", "pl")
            quantity: Number of proxies to buy (default: 1)

        Returns:
            dict with {order_id, host, port, username, password}

        Raises:
            ProxyServiceError: If purchase fails
        """
        if not self.enabled:
            raise ProxyServiceError("IPRoyal API token not configured")

        try:
            # Step 1: Get products to find ISP product/plan/location IDs
            products = await self.get_products()
            isp_product = self._find_isp_product(products)

            if not isp_product:
                raise ProxyServiceError("ISP product not found in IPRoyal catalog")

            product_id = isp_product["id"]

            # Find the 30-day plan
            plan_id = None
            for plan in isp_product.get("plans", []):
                if "30" in str(plan.get("name", "")):
                    plan_id = plan["id"]
                    break
            if not plan_id and isp_product.get("plans"):
                plan_id = isp_product["plans"][0]["id"]

            # Find the country location by name
            country_name = COUNTRY_MAP.get(country.lower(), country)
            location_id = None
            for loc in isp_product.get("locations", []):
                if loc["name"].lower() == country_name.lower():
                    if loc.get("out_of_stock"):
                        raise ProxyServiceError(
                            f"ISP proxies for '{country_name}' are currently out of stock"
                        )
                    location_id = loc["id"]
                    break

            if not location_id:
                raise ProxyServiceError(
                    f"Country '{country}' ({country_name}) not available for ISP proxies"
                )

            # Step 2: Create the order
            order_payload = {
                "product_id": product_id,
                "product_plan_id": plan_id,
                "product_location_id": location_id,
                "quantity": quantity,
            }

            logger.info(
                f"Purchasing ISP proxy: country={country_name}, "
                f"product={product_id}, plan={plan_id}, loc={location_id}, qty={quantity}"
            )

            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.post(
                    f"{BASE_URL}/orders",
                    headers=self._headers,
                    json=order_payload,
                )
                resp.raise_for_status()
                order_data = resp.json()

            # Handle {"data": {...}} wrapper
            if isinstance(order_data, dict) and "data" in order_data:
                order_data = order_data["data"]

            order_id = order_data.get("id") or order_data.get("order_id")
            logger.info(f"ISP proxy purchased: order_id={order_id}")

            # Step 3: Get proxy credentials from the order
            credentials = await self.get_order_credentials(order_id)
            credentials["order_id"] = str(order_id)

            return credentials

        except httpx.HTTPStatusError as e:
            error_detail = e.response.text[:500] if e.response else str(e)
            logger.error(f"IPRoyal API error: {e.response.status_code} — {error_detail}")
            raise ProxyServiceError(f"Failed to purchase proxy: {error_detail}")
        except ProxyServiceError:
            raise
        except Exception as e:
            logger.error(f"Unexpected error purchasing proxy: {e}", exc_info=True)
            raise ProxyServiceError(f"Failed to purchase proxy: {e}")

    async def get_order_credentials(self, order_id: str) -> dict:
        """
        Get proxy credentials for an order.

        Returns:
            dict with {host, port, username, password}
        """
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{BASE_URL}/orders/{order_id}",
                headers=self._headers,
            )
            resp.raise_for_status()
            data = resp.json()

        # Handle {"data": {...}} wrapper
        if isinstance(data, dict) and "data" in data:
            data = data["data"]

        # Extract proxy connection details from order response
        proxies = data.get("proxies", [])
        if proxies:
            proxy = proxies[0]
            return {
                "host": proxy.get("hostname") or proxy.get("host") or proxy.get("ip"),
                "port": int(proxy.get("port", 0)),
                "username": proxy.get("username", ""),
                "password": proxy.get("password", ""),
            }

        # Fallback: credentials might be at order level
        return {
            "host": data.get("hostname") or data.get("host", ""),
            "port": int(data.get("port", 0)),
            "username": data.get("username", ""),
            "password": data.get("password", ""),
        }

    @staticmethod
    def _find_isp_product(products: list[dict]) -> Optional[dict]:
        """Find the ISP product from the product catalog."""
        for product in products:
            name = product.get("name", "").lower()
            if name == "isp":
                return product
        # Fallback: look for static-residential or similar
        for product in products:
            name = product.get("name", "").lower()
            if "static" in name or "isp" in name:
                return product
        return None


# Module-level singleton
proxy_service = IPRoyalProxyService()
