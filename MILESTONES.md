# Trip Tracker milestones

## Verify the 1.5.8 rollout

Local tests cover the shared summaries and delayed GPS updates. The following checks
require an authorized deployment of the [release](https://github.com/cosmicc/trip-tracker/releases/tag/v1.5.8).

- [ ] Follow the [upgrade guide](INSTALL.md#portainer-upgrade-and-images) to deploy both
  matching images. Verify healthy services, version 1.5.8 and successful OwnTracks intake.
- [ ] After the first background pass, verify that Dashboard and Work Trips agree on
  current-month mileage, event count and reimbursement. Confirm that the next GPS update
  appears on both pages and that switching months preserves the selected totals.
- [ ] Time five warm requests each to `/dashboard/content` and `/trips/content`. Record
  cold loads separately. Confirm that repeated reads avoid full path recalculation and
  investigate any regression against the previous release using aggregate timings only.
