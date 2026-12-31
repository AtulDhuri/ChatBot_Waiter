# Module Entitlements and Rooms v1

Status: agreed product scope, not yet implemented.

## Modules

| Module | Type | Requirement |
|---|---|---|
| Kitchen | Main | Core module |
| Waiter | Main | Requires Kitchen |
| Manager | Main | Independent |
| Customer QR ordering | Optional | Requires Kitchen |
| Rooms | Optional | Requires Kitchen for food ordering |

Module access must be enforced by the server, not only by hiding UI. A
subscription can be valid while a particular module is disabled for that
tenant. Disabling Kitchen must block Customer, Waiter, and Rooms food
ordering. Subscription/billing pages must remain reachable so a client can
renew.

## Charging

Module prices belong in a configurable catalog. The exact prices and package
rules are not yet decided.

## Rooms v1

Rooms v1 deliberately excludes room rent, meal plans, included-food balances,
and consolidated hotel folios.

- A booking has a unique booking number within the hotel.
- The room number is only the current delivery location and is optional.
- One booking may have multiple rooms.
- Food orders are attached to the booking number, not the room.
- Kitchen/KOT displays both booking number and room.
- Food orders for a booking can be combined into one separate food bill.
- Food payment is tracked separately from room charges.
- Room changes do not change the food-bill owner.

## Out of scope for Rooms v1

- Included food and special-request deductions.
- Meal plans and package balances.
- A combined room-and-food folio.
- Integration with an external hotel booking system.

## Implementation order

1. Add module catalog and tenant entitlement storage, then enforce it.
2. Add booking CRUD with booking-number validation.
3. Add Rooms food ordering into the existing Kitchen/KOT flow.
4. Add separate food billing and payment for a booking.
5. Add regression tests for module access and booking isolation.
