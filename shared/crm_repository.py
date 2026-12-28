from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.database.models import Community


class CRMRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_regulator(self, id_community: int) -> str | None:
        """The code of the community's regulator, whose rules its keys follow."""
        regulator: str | None = await self.session.scalar(
            select(Community.regulator).where(Community.id == id_community)
        )
        return regulator
