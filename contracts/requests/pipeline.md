# Requests from pipeline

1. **A way to use the source again after `/pause off`.** `ListingSource` says that after one
   `SourceBlocked` the same object raises it for ever, and `/pause off` must clear a block. In a
   running app the two contradict: the owner clears the block, the next search raises at once, and
   the app is blocked again until it is restarted. Smallest change: `def clear_block(self) -> None`
   on `ListingSource`, "called by the pipeline only after the owner cleared the block", and the same
   on `FakeSource`. The pipeline would call it when it sees `blocked_reason` go back to null.
   Meanwhile: the BLOCKED notice tells the owner to restart the app if the block comes back at once.
2. **README, Flow:** may alerts that were already decided go out while blocked? The pipeline does
   send them, since that asks nothing of Mercari. While paused it sends no alerts.
3. **For information:** the plan's 300 item pages a day leave out their photos (4 to 10 each).
