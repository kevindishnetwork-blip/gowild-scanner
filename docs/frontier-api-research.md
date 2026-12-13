# Frontier Airlines GoWild API Research

## How Frontier's Flight Search Works

### Flow
1. User fills search form on `flyfrontier.com`
2. Click Search → form POSTs to `booking.flyfrontier.com/Flight/Select`
3. Session cookies from flyfrontier.com are required (direct access redirects back)
4. Response is server-rendered HTML containing `window.FlightData` (HTML-encoded JSON, ~211KB)
5. Vue.js SPA hydrates the data for client-side rendering

### Data Location
- `window.FlightData` - HTML-encoded JSON string embedded in the page
- Requires HTML entity decoding (`&quot;` → `"`, `&amp;` → `&`)
- Has a bug: `otpData` field contains nested JSON with unescaped quotes
  - Fix: `raw.replace(/"otpData":"(\[.*?\])"/g, ...escape inner quotes...)`

## FlightData JSON Structure

### Top Level
```
{
  calendarLink: string,
  journeys: Journey[],           // Main flight data
  calendarSections: Section[],   // Date navigation
  fareTypeBy: "GW",              // Current fare type (GW = GoWild)
  lowestStandardAmount: 230.58,
  lowestDDAmount: number,
  lowestGWAmount: 15.41,         // Lowest GoWild fare
  lowestMiles: number,
  isGoWildOutOfRange: false,     // If date is outside GoWild booking window
  isRoundTrip: false,
  originOne: "IAH",
  destinationOne: "DEN",
  departureDateOne: "2026-12-06",
  paxCount: 1,
  ...
}
```

### Journey Object
```
{
  isReturnTrip: false,
  flights: Flight[],             // Array of available flights
  departureDate: "2026-12-06T00:00:00",
  departureStation: "IAH",
  arrivalStation: "DEN",
  departureStationFormatted: "Houston (Intercontinental), TX (IAH)",
  arrivalStationFormatted: "Denver, CO (DEN)",
  lowestFareFlight: { lowestDiscountDenFare, lowestStandardFare },
  ...
}
```

### Flight Object (KEY DATA)
```
{
  legs: Leg[],                           // Flight segments
  duration: "2 hrs 39 min",
  stops: null,
  stopCount: 0,
  stopsText: "Nonstop",
  
  // FARES
  standardFare: 328.98,                  // Regular fare
  discountDenFare: 327.98,               // Discount Den fare
  goWildFare: 15.41,                     // GoWild fare (-1 when unavailable!)
  bizedFare: 15.41,
  firstClassFare: 0,
  milesFare: 0,
  economyFare: 75.41,                    // Economy bundle
  premiumFare: 105.41,                   // Premium bundle
  businessFare: 180.41,                  // Business bundle
  
  // AVAILABILITY
  isGoWildFareEnabled: true,             // KEY FLAG: is GoWild available?
  standardFareSeatsRemaining: null,
  goWildFareSeatsRemaining: null,
  
  // BOOKING KEYS
  goWildFareKey: "...",                  // For booking
  standardFareKey: "...",
  
  isLowestFare: true,
  isNextDayArrival: false,
  ...
}
```

### Leg Object
```
{
  departureStation: "IAH",
  arrivalStation: "DEN",
  departureDate: "2026-12-06T06:00:00",
  arrivalDate: "2026-12-06T07:39:00",
  departureDateUtc: "2026-12-06T12:00:00Z",
  arrivalDateUtc: "2026-12-06T14:39:00Z",
  departureDateFormatted: "6:00 AM",
  arrivalDateFormatted: "7:39 AM",
  duration: "02:39:00",
  durationFormatted: "2 hrs 39 min",
  flightNumber: 3229,
  carrierCode: "F9",
  flightTime: "2hrs 39min",
  isFirstClassAvailable: true,
  firstClassSeatAvailable: true,
  legFirstSeatAvailabiltyCount: 4,
  ...
}
```

## Key Findings

### GoWild Fare Detection
- `flight.isGoWildFareEnabled === true` → GoWild available
- `flight.goWildFare > 0` → GoWild price (typically ~$15.41)
- `flight.goWildFare === -1` → GoWild sold out or not eligible

### Sample Results (IAH → DEN, Dec 6 2026)
- F9 3229: 6:00 AM → 7:39 AM, Nonstop, **$15.41 GoWild** ✓
- F9 3227: 12:12 PM → 1:55 PM, Nonstop, GoWild SOLD OUT ✗
- F9 2995: 8:40 PM → 10:31 PM, Nonstop, **$15.41 GoWild** ✓
- Connecting flights: GoWild NOT eligible

### Public Endpoints
- `GET https://booking.flyfrontier.com/Resource/GetMarkets` - Returns all Frontier airports (no auth needed)
- Flight search requires session from flyfrontier.com (cookies)

## Architecture for GoWild Scanner App

### Backend Proxy Service Required
1. **Session Management**: Maintain browser session with flyfrontier.com
2. **Search Queries**: Submit search forms to booking.flyfrontier.com
3. **Data Extraction**: Parse HTML response, decode FlightData JSON
4. **Filtering**: Extract only flights where `isGoWildFareEnabled === true`
5. **Caching**: Cache results briefly (availability changes constantly)
6. **API**: Serve filtered results to mobile app

### Tech Options
- **Puppeteer/Playwright**: Full browser automation (handles DataDome bot protection)
- **HTTP client + cookie jar**: Lighter weight, may need to handle bot protection
- **Serverless**: AWS Lambda / Cloudflare Workers for the proxy

### Bot Protection
- DataDome is active on booking.flyfrontier.com
- Full browser automation (Puppeteer) may be needed to bypass
- Session from flyfrontier.com required for booking.flyfrontier.com to work
