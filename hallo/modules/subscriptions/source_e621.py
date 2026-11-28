from typing import TYPE_CHECKING

from yippi import Post, Rating, AsyncYippiClient

from hallo.destination import Channel, User, Destination
from hallo.events import EventMessage, EventMessageWithPhoto
from hallo.modules.subscriptions.stream_source import StreamSource, Key
from hallo.modules.subscriptions.common_e6_key import E6KeysCommon
from hallo.server import Server

if TYPE_CHECKING:
    from hallo.modules.subscriptions.subscription_repo import SubscriptionRepo


def e6_client_from_input(user: User, sub_repo: 'SubscriptionRepo') -> AsyncYippiClient:
    e6_keys = sub_repo.get_common_config_by_type(E6KeysCommon)
    e6_client = e6_keys.get_client_by_user(user)
    return e6_client


class E621Source(StreamSource[Post]):
    type_name: str = "e621"
    type_names: list[str] = ["e621", "e621 search", "search e621"]

    def __init__(
            self,
            search: str,
            e6_client: AsyncYippiClient,
            owner: User,
            last_keys: list[Key] = None
    ) -> None:
        super().__init__(last_keys)
        self.search: str = search
        self.e6_client: AsyncYippiClient = e6_client
        self.owner: User = owner

    def matches_name(self, name_clean: str) -> bool:
        return name_clean == self.search.lower().strip()

    @property
    def title(self) -> str:
        return f"search for \"{self.search}\""

    @classmethod
    async def from_input(cls, argument: str, user: User, sub_repo: 'SubscriptionRepo') -> 'E621Source':
        e6_client = e6_client_from_input(user, sub_repo)
        return E621Source(
            argument,
            e6_client,
            user
        )

    async def current_state(self) -> list[Post]:
        return await self.e6_client.posts(self.search)

    def item_to_key(self, item: Post) -> Key:
        return item.id

    async def item_to_event(
            self,
            server: Server,
            channel: Channel | None,
            user: User | None,
            item: Post
    ) -> EventMessage:
        link = f"https://e621.net/posts/{item.id}"
        # Create rating string
        rating_dict = {Rating.EXPLICIT: "(Explicit)", Rating.QUESTIONABLE: "(Questionable)", Rating.SAFE: "(Safe)"}
        rating = rating_dict.get(item.rating, "(Unknown)")
        # Construct output
        output = f'Update on "{self.search}" e621 search. {link} {rating}'
        if item.file_meta["ext"] in ["swf", "webm"] or item.file["url"] is None:
            return EventMessage(server, channel, user, output, inbound=False)
        image_url = item.file["url"]
        return EventMessageWithPhoto(
            server, channel, user, output, image_url, inbound=False
        )

    @classmethod
    def from_json(cls, json_data: dict, destination: Destination, sub_repo: 'SubscriptionRepo') -> 'E621Source':
        user_addr = json_data["e621_user_address"]
        owner = destination.server.get_user_by_address(user_addr)
        e6_client = e6_client_from_input(owner, sub_repo)
        return E621Source(
            json_data["search"],
            e6_client,
            owner,
            json_data["last_keys"]
        )

    def to_json(self) -> dict:
        return {
            "type": self.type_name,
            "last_keys": self.last_keys,
            "search": self.search,
            "e621_user_address": self.owner.address
        }
