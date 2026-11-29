import asyncio
from datetime import timedelta, time, date
from typing import TYPE_CHECKING, Type

from hallo.events import EventMessage, EventMinute, Event
from hallo.inc.commons import Commons
from hallo.modules.dailys.dailys_field import DailysField, DailysException
from hallo.modules.dailys.field_sleep import DailysSleepField
from hallo.modules.dailys.field_mood_models import MoodTime, MoodDay, MoodTriggeredCache, MoodTimeList

if TYPE_CHECKING:
    from hallo.modules.dailys.dailys_spreadsheet import DailysSpreadsheet


class DailysMoodField(DailysField):
    """
    DailysMoodField defines all the interactions for the `mood` type of dailys data entry.
    This is everything about how Hallo parses messages for mood measurements, how it sends out requests, etc
    """
    type_name = "mood"
    STATUS_COMMANDS = ["mood status", "mood status", "view mood"]

    def __init__(self, spreadsheet: 'DailysSpreadsheet', times: list[MoodTime], moods: list[str]) -> None:
        super().__init__(spreadsheet)
        self.times: list[MoodTime] = times
        self.time_list: MoodTimeList = MoodTimeList(times)
        self.moods: list[str] = moods
        self.lock = asyncio.Lock()
        self.triggered_cache = MoodTriggeredCache()

    @staticmethod
    async def create_from_input(event: EventMessage, spreadsheet: 'DailysSpreadsheet') -> 'DailysMoodField':
        return await DailysMoodField.create_from_spreadsheet(spreadsheet)

    @staticmethod
    async def create_from_spreadsheet(spreadsheet: 'DailysSpreadsheet') -> 'DailysMoodField':
        static_data = await spreadsheet.read_path("stats/mood/static/")
        if len(static_data) == 0:
            raise DailysException(
                "Mood field static data has not been set up on dailys system."
            )
        moods = static_data[0]["data"]["moods"]
        times = []
        for time_str in static_data[0]["data"]["times"]:
            times.append(MoodTime.from_str(time_str))
        # Return new field
        return DailysMoodField(spreadsheet, times, moods)

    @staticmethod
    def passive_events() -> list[Type[Event]]:
        return [EventMessage, EventMinute]

    async def get_current_mood_data(self, mood_date: date) -> MoodDay:
        """
        Returns the current mood data, and the day offset. Which might be today's or it could be yesterday's,
        if that is not done yet.
        """
        async with self.lock:
            # Get today's data, unless it's empty, then get yesterday's, unless it's full, then use today's.
            today_data = await self.fetch_mood_day_for_date(mood_date)
            if today_data.is_empty():
                yesterday_date = mood_date - timedelta(1)
                yesterday_data = await self.fetch_mood_day_for_date(yesterday_date)
                if yesterday_data.is_empty() or yesterday_data.is_full(self.times):
                    return today_data
                return yesterday_data
            return today_data

    async def fetch_mood_day_for_date(self, mood_date: date) -> MoodDay:
        raw = await self.load_data(mood_date)
        return MoodDay.from_dict(raw, mood_date)

    async def has_triggered_for_time(self, mood_date: date, time_val: MoodTime) -> bool:
        # Check cache for true values
        if self.triggered_cache.has_triggered(mood_date, time_val):
            return True
        # Get the current data
        mood_day = await self.get_current_mood_data(mood_date)
        # If sleep message, and today hasn't got previous mood measurements, return true (don't cache)
        if time_val.is_sleep() and len(self.times) > 1 and mood_day.is_empty():
            return True
        # See if time has been queried or measured
        triggered = mood_day.has_time(time_val)
        # Update cache
        if triggered:
            self.triggered_cache.save_triggered(mood_day.mood_date, time_val)
        return triggered

    async def passive_trigger(self, evt: Event) -> None:
        msg_date = evt.get_send_time().date()
        mood_day = await self.get_current_mood_data(msg_date)
        if Commons.isinstance(evt, EventMinute):
            return await self._passive_minute(evt, mood_day)
        if Commons.isinstance(evt, EventMessage):
            return await self._passive_message(evt, mood_day)
        return None

    async def _passive_minute(self, evt: EventMinute, mood_day: MoodDay) -> None:
        latest_time = self.time_list.most_recent_time(evt.get_send_time().time())
        if latest_time is None:
            return None
        if not mood_day.has_time(latest_time):
            return await self.send_mood_query(mood_day, latest_time)
        return None

    async def _passive_message(self, evt: EventMessage, mood_day: MoodDay) -> None:
        input_clean = evt.text.strip().lower()
        # Check if it's asking for current mood status
        if input_clean in self.STATUS_COMMANDS:
            return await self.post_mood_status(evt)
        # Check if it's a morning message
        if input_clean in DailysSleepField.WAKE_WORDS:
            if self.time_list.has_wake() and not mood_day.has_wake_time():
                return await self.send_mood_query(mood_day, MoodTime(MoodTime.WAKE))
            return None
        # Check if it's a night message
        if input_clean in DailysSleepField.SLEEP_WORDS:
            if self.time_list.has_sleep() and mood_day.awaiting_sleep(self.time_list):
                return await self.send_mood_query(mood_day, MoodTime(MoodTime.SLEEP))
            return None
        # Check if it's a reply to a mood message
        input_split = input_clean.split()
        unanswered_requests = mood_day.list_unanswered_requests()
        if evt.reply_to_msg_id is not None:
            unanswered_ids = {request.message_id: request for request in unanswered_requests}
            target_request = unanswered_ids.get(evt.reply_to_msg_id)
            if target_request is not None:
                return await self.process_mood_response(
                    evt, input_split[-1], target_request.mood_time, mood_day
                )
        # Determine whether the message starts with the mood acronym
        starts_with_acronym = input_split[0].upper() == self.mood_acronym() if len(input_split) >= 2 else False
        if starts_with_acronym:
            input_split = input_split[1:]
        # Check if there's an unanswered mood message
        if len(input_split) == 1:
            if len(unanswered_requests) > 0:
                if self.is_mood_measurement(input_split[0]):
                    return await self.process_mood_response(
                        evt, input_split[0], unanswered_requests[-1].mood_time, mood_day
                    )
                if starts_with_acronym:
                    return await evt.reply(evt.create_response("This mood measurement value does not look correct"))
                return None
            if starts_with_acronym:
                return await evt.reply(evt.create_response(
                    "Is this a mood measurement, because I can't find a mood query."
                ))
            return None
        # Check if they have specified a time for the message
        if starts_with_acronym and len(input_split) == 2:
            time_str = input_split[0]
            try:
                mood_time = self.str_to_mood_time(time_str)
            except ValueError:
                return await evt.reply(evt.create_response(f"Could not parse \"{time_str}\" as mood measurement time"))
            if not self.time_list.contains_time(mood_time):
                return await evt.reply(evt.create_response(
                    f"That time value \"{time_str}\" is not being tracked for mood measurements."
                ))
            return await self.process_mood_response(evt, input_split[-1], mood_time, mood_day)
        return None

    def mood_acronym(self) -> str:
        return "".join([m[0] for m in self.moods]).upper()

    def is_mood_measurement(self, message: str) -> bool:
        msg_clean = message.strip()
        if not msg_clean.isdigit():
            return False
        if len(msg_clean) != len(self.moods):
            return False
        for char in msg_clean:
            if char not in "12345":
                return False
        return True

    # noinspection PyMethodMayBeStatic
    def str_to_mood_time(self, time_str: str) -> MoodTime:
        time_str = time_str.lower()
        if time_str in DailysSleepField.WAKE_WORDS:
            return MoodTime(MoodTime.WAKE)
        elif time_str in DailysSleepField.SLEEP_WORDS:
            return MoodTime(MoodTime.SLEEP)
        else:
            try:
                return MoodTime(time(int(time_str[:2]), int(time_str[-2:])))
            except ValueError:
                pass
        raise ValueError(f"Could not parse time val {time_str} as a mood time")

    async def send_mood_query(self, mood_day: MoodDay, time_val: MoodTime) -> None:
        # Construct message
        msg = (
            "Hello, this is your {} mood check. How are you feeling (scale from 1-5) "
            "in these categories: {}".format(time_val, ", ".join(self.moods))
        )
        # Send message
        evt = await self.message_channel(msg)
        # Get message_id, if telegram outbound message
        sent_msg_id = evt.message_id
        # Update data
        async with self.lock:
            # Fetch new mood day, in case other changes happened
            mood_day = await self.fetch_mood_day_for_date(mood_day.mood_date)
            # Add new request and save
            mood_day.add_request(time_val, sent_msg_id)
            await self.save_day(mood_day)
        return None

    async def process_mood_response(
            self,
            evt: EventMessage,
            mood_str: str,
            time_val: MoodTime,
            mood_day: MoodDay,
    ) -> None:
        if len(mood_str) != len(self.moods):
            return await evt.reply(evt.create_response(
                "This mood measurement doesn't seem to have the right number of datapoints"
            ))
        async with self.lock:
            # Parse measurement data
            measurement_data = {
                mood_key: mood_val for mood_key, mood_val in zip(self.moods, [int(x) for x in mood_str])
            }
            # Re-fetch mood day in case it has changed (e.g. other measurements came in)
            mood_day = await self.fetch_mood_day_for_date(mood_day.mood_date)
            # Set the measurement and save
            mood_day.set_measurement(time_val, measurement_data)
            await self.save_day(mood_day)
        return await evt.reply(evt.create_response(
            f"Added mood stat {mood_str} for time: {time_val} and date: {mood_day.mood_date.isoformat()}"
        ))

    async def post_mood_status(self, evt: EventMessage) -> None:
        msg_date = evt.get_send_time().date()
        mood_day: MoodDay = await self.get_current_mood_data(msg_date)
        msg_lines = [f"Actual date: {msg_date.isoformat()}"]
        msg_lines += [f"Mood measurement date: {mood_day.mood_date.isoformat()}"]
        # Add the mood fields
        mood_fields = self.moods
        mood_acronym = "".join(field[0] for field in mood_fields).upper()
        msg_lines += [f"Mood fields: ({mood_acronym})"]
        for mood_field in mood_fields:
            msg_lines += [f"- {mood_field}"]
        # Add the mood entries for today
        msg_lines += ["Mood day entries:"]
        mood_times = self.time_list.sorted()
        for mood_time in mood_times:
            mood_entry = mood_day.get_entry(mood_time)
            entry_str = "None"
            if mood_entry is not None:
                entry_str = mood_entry.to_status_str(mood_fields)
            msg_lines += [f"- {mood_time}: {entry_str}"]
        msg = "\n".join(msg_lines)
        return await evt.reply(evt.create_response(msg))

    async def save_day(self, mood_day: MoodDay) -> None:
        data = mood_day.to_dict()
        await self.save_data(data, mood_day.mood_date)

    def to_json(self) -> dict:
        return {
            "type_name": self.type_name
        }

    @staticmethod
    async def from_json(json_obj: dict, spreadsheet: 'DailysSpreadsheet') -> 'DailysMoodField':
        return await DailysMoodField.create_from_spreadsheet(spreadsheet)
