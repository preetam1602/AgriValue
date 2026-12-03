# AgriValue frontend

React and TypeScript with Vite, connected to the FastAPI backend.

## Run locally

In one terminal, from `Backend` (after configuring `.env` and applying migrations):

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

In another terminal, from `Frontend`:

```powershell
npm install
npm run dev
```

Open the URL printed by Vite (normally `http://localhost:5173`). Restart Vite
if it was already running before the proxy configuration was added.
Vite forwards `/api` to `http://127.0.0.1:8000`; the browser uses the same
origin for the page and API, so local development does not require CORS.
The preview command uses the same proxy. Run `npm run build` for TypeScript
validation and a production build.

## Connected flows

- Get started opens OTP sign-in. The request and verification call the accounts
  API. In backend demo mode the screen displays the returned development OTP;
  it does not claim SMS delivery. Errors preserve the mobile number.
- Sign-in offers two independent device options. "Keep me signed in" is on
  initially and stores the session in `localStorage` so closing the browser
  does not force another OTP. Turning it off uses tab-scoped `sessionStorage`.
  "Remember my number" is optional and saves the number and language only
  after successful verification. Shared-device users can leave both off.
- A returning signed-in user opens Home directly. After sign-out or session
  expiry, remembered-number users see a masked number and can send an OTP
  without typing it again. "Use another number" removes the remembered number.
  Remembering a number never signs anyone in or bypasses OTP verification.
- Protected requests include the bearer token. A 401 triggers a shared refresh
  request and one retry; an invalid refresh session signs the user out. The
  backend refresh token expires after seven days and rotates on refresh.
  Browser Web Locks coordinate persistent-session refresh across tabs where
  available; storage events synchronize sign-out between tabs.
- Private screens require sign-in. Profile loads from `/me` and saves name and
  language. Sign out revokes the refresh token and clears the local session;
  if the server is unreachable, the local session is still cleared. Sign-out
  first explains that closing the page is enough when staying signed in was
  selected. Explicit sign-out clears credentials from both browser stores,
  while an opted-in remembered number remains available for the next OTP.
- Home and Harvests load real farms and harvests. Add harvest reuses an existing
  farm or creates one with district, village, coordinates, area and capacities,
  then saves the harvest with the backend's unit codes and field names.
- If farm creation succeeds but harvest validation fails, the saved farm stays
  selected for retry. High-quantity warnings require explicit confirmation.
- `/reference-data` supplies approved districts, active crop codes, varieties,
  grades and bag weights. Configure `PILOT_DISTRICTS` and `CROPS` in the backend
  `.env` and restart the backend before entry. Empty configuration leaves detail fields editable but disables unavailable
  dropdowns and saving, with an explanation; no crop or district values are invented.

The homepage retains English and Kannada copy. The farmer screens currently
use English; profile language controls backend error localization. The Markets screen connects to the backend market directories, latest prices,
price history, exact-category market comparisons, forecasts and forecast
evaluations. Choose a market, optionally choose crop/variety, then Load results.
History and comparison require crop, variety, grade and unit. Each directory and
result list supports pagination. Reports show their original units, source
provenance and quality flags; stale reports remain labeled. Forecasts display
backend publication status and withholding reasons through Forecast quality.

Market data must be imported into the configured application database. Local
CSV bundles and standalone evaluation databases do not automatically appear in
the frontend. Empty imports and missing evaluations show explicit empty states.
See `Backend/README.md` for import and evaluation commands. Recommendations are
not issued as probability-based storage advice; homepage recommendation previews remain labeled samples.

### Harvest comparisons

In **Harvests**, choose **Compare sale options** on a real harvest. Crop/harvest
selection uses saved records; load older harvests to access additional recorded
crops. Market choices require verified source mappings for the recorded variety
and grade. Unsupported crops/grades remain explicit and no alternative is inferred.

Choose a market and sell-now or one-month timing, then enter sourced costs and
effective dates. Blank means unknown; an explicit zero means a known zero value.
Verified references, when configured, are shown separately and are not reposted
as farmer-verified values. Enter positive-cost payment dates and any relevant
financing terms. Add independently quoted options, declare cash/budget constraints
if applicable, then **Compare and save results**. The backend reads saved evaluated
forecasts only; requests never train models. Unavailable forecasts or stale prices
remain exclusions, while compatible sell-now alternatives can still be evaluated.

Results show estimated ranks, itemized returns, quantities, sale/payment/reporting
dates, source/quote evidence and reasons. A rank is not a profit probability or a
storage recommendation. Saved comparisons reopen under their harvest; changed
data/inputs mark them historical without rewriting amounts. Loading/errors keep
entered values, async responses are scoped to the current view, and the panel uses
the existing responsive cards, fields, buttons and expandable calculations.

Apply backend migration **0008** (including required predecessors) before serving
this workflow. It saves comparison history without fabricating earlier results.
No demo crop/market/cost/forecast is seeded. Existing datasets still need approved
crop-source mappings and sufficient history before more crops become eligible.

## Production routing

The build uses relative `/api/v1` URLs. Configure the production reverse proxy
to forward `/api` to FastAPI while serving the frontend assets and terminating
HTTPS. Vite's development proxy is not part of the static production build.
Follow the backend README for trusted proxy and production security settings.

The hero asset is stored in `public/images/ragi-farmer.png`.

## Nearby markets

In Markets, click **Use my current location**, allow location access, and choose
a 5, 10, 25 or 50 km radius. The browser must use HTTPS or localhost. Results
are ordered by straight-line distance; they are not driving-distance estimates.
The page displays device accuracy and explains missing coordinate coverage.
**Browse all markets** removes the location filter.

The backend reads the imported directory's `coordinates_json`. A market needs
one distinct valid coordinate pair; missing, invalid or conflicting locations
are excluded from nearby results. No geocoding or database migration is needed.
Import the historical bundle into the application database first; the presence
of CSV files alone does not populate the API. Restart the backend after applying
the nearby-search fix.
## Pagination

Market reports use signed backend cursors with Next/Previous controls. When an
import invalidates a walk, Reload reports starts again. Farm/harvest lists load
bounded pages, expose load-more controls, and mark incomplete counts with `+`.

A synthetic navigation fixture is available for manual UI review:

```powershell
node tests/pagination-ui-server.mjs
```

Open `http://127.0.0.1:5179/pagination-qa`, select the synthetic market, and load
reports. Check Next, Previous, then Simulate completed import followed by Next
and Reload reports. The fixture uses no database or upstream requests. Stop it
with Ctrl+C. It is not part of the production entry point.
