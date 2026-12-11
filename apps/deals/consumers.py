"""
DealRoomConsumer — WebSocket consumer kwa deal rooms.
UserConsumer — WebSocket consumer kwa matukio ya mtumiaji (unread,
notifications za rooms zote, n.k.).
"""
import asyncio

from django.db import models

from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.db import database_sync_to_async
from django.contrib.auth.models import AnonymousUser


class DealRoomConsumer(AsyncJsonWebsocketConsumer):

    async def connect(self):
        self.user = self.scope.get("user")
        self.room_id = self.scope["url_route"]["kwargs"].get("room_id")
        self.group_name = f"deal_room_{self.room_id}"
        self._heartbeat_task = None

        # ⚠️ MUHIMU: accept() kwanza ili code ya kufunga ifike kwa mteja.
        # Bila hii, Daphne hurudisha 403 na kivinjari kinaona 1006.
        await self.accept()

        # Auth
        if not self.user or isinstance(self.user, AnonymousUser):
            await self.close(code=4001)
            return

        # Participant check
        is_participant = await self._is_participant()
        if not is_participant:
            await self.close(code=4003)
            return

        # Join group
        await self.channel_layer.group_add(self.group_name, self.channel_name)

        # Tuma "connected" kwa mteja
        await self.send_json({
            "type": "connected",
            "room_id": self.room_id,
            "user_id": self.user.id,
        })

        # ✅ Heartbeat: kila sekunde 30, tuma "ping" kwa mteja
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def disconnect(self, code):
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        if hasattr(self, "group_name"):
            await self.channel_layer.group_discard(
                self.group_name, self.channel_name
            )

    async def _heartbeat_loop(self):
        """Tuma ping kila sekunde 30 (Cloudflare ina timeout ya 100s)."""
        try:
            while True:
                await asyncio.sleep(30)
                try:
                    await self.send_json({"type": "ping"})
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    async def receive_json(self, content, **kwargs):
        msg_type = content.get("type")

        if msg_type == "ping":
            await self.send_json({"type": "pong"})
            return

        if msg_type == "pong":
            return

        if msg_type == "typing":
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "typing.event",
                    "user_id": self.user.id,
                    "user_name": getattr(self.user, "full_name", None)
                    or self.user.email,
                    "is_typing": bool(content.get("is_typing")),
                },
            )
            return

        # Ujumbe wa kawaida (message) unaendelea kupitia HTTP POST.
        # Broadcast ya ujumbe mpya inafanywa na views/services kupitia
        # `broadcast_deal_event()` (ona apps/deals/services/ws_broadcast.py).

    # ── Group event handlers ──

    async def typing_event(self, event):
        # Usimtumie mtumiaji mwenyewe typing yake
        if event["user_id"] == self.user.id:
            return
        await self.send_json({
            "type": "typing",
            "user_id": event["user_id"],
            "user_name": event["user_name"],
            "is_typing": event["is_typing"],
        })

    async def deal_event(self, event):
        """Handler ya jumla kwa broadcast ya ujumbe/ofa/deal update."""
        # Tuma payload yote kwa mteja
        await self.send_json({
            "type": event.get("event_type", "message"),
            "room_id": self.room_id,
            "payload": event.get("payload", {}),
        })

    @database_sync_to_async
    def _is_participant(self):
        from .models import DealRoom
        return DealRoom.objects.filter(pk=self.room_id).filter(
            models.Q(buyer_id=self.user.id) | models.Q(seller_id=self.user.id)
        ).exists()


# ============================================================
# USER CONSUMER — matukio ya mtumiaji (B11)
# ============================================================
class UserConsumer(AsyncJsonWebsocketConsumer):
    """
    WebSocket ya mtumiaji mmoja (si room moja).

    Inatumika kwa:
      - unread za rooms zote (badge kwenye orodha ya deals)
      - notifications za deal_update / message / offer za rooms
        ambazo mtumiaji hayupo ndani yake
      - push fallback

    URL: /ws/user/?token=<jwt>
    Group: user_{id}
    """

    async def connect(self):
        self.user = self.scope.get("user")
        self._heartbeat_task = None

        await self.accept()

        if not self.user or isinstance(self.user, AnonymousUser):
            await self.close(code=4001)
            return

        self.group_name = f"user_{self.user.id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)

        await self.send_json({
            "type": "connected",
            "user_id": self.user.id,
        })

        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def disconnect(self, code):
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        if hasattr(self, "group_name"):
            await self.channel_layer.group_discard(
                self.group_name, self.channel_name
            )

    async def _heartbeat_loop(self):
        try:
            while True:
                await asyncio.sleep(30)
                try:
                    await self.send_json({"type": "ping"})
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    async def receive_json(self, content, **kwargs):
        msg_type = content.get("type")
        if msg_type == "ping":
            await self.send_json({"type": "pong"})
            return
        if msg_type == "pong":
            return
        # Hakuna matukio mengine ya client kwa sasa.

    async def user_event(self, event):
        """Handler ya broadcast_user_event (ws_broadcast.py)."""
        await self.send_json({
            "type": event.get("event_type", "user_event"),
            "payload": event.get("payload", {}),
        })