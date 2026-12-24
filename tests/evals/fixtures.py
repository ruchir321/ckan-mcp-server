"""Offline-replayed multi-section documentation fixtures for retrieval evaluation.

Each corpus models the structure, vocabulary, and section depth of public municipal
open-data documentation (HTML standards pages, multi-heading bylaw PDFs, and
resource-attached README/methodology PDFs) so retrieval recall can be graded
deterministically without live network calls.
"""

from ckan_mcp_server.documents import Page

# Pad early sections on long HTML pages so target rules sit past the 30,000-char
# raw-read cap (mirroring the post-30k retrieval regime from the audit).
_FILLER_LINE = (
    "Administrative overview and historical context for municipal open data publishing, "
    "scheduled annual updates, public portal notices, and archival records. "
)
_POST_30K_PAD = "\n\n".join(f"Background note {i}. " + (_FILLER_LINE * 3) for i in range(75))


SHORT_TERM_RENTALS_PAGES = [
    Page(
        url="https://portal.example/short-term-rentals/",
        title="Short-Term Rentals",
        content_type="html",
        text=(
            "# Program Overview\n"
            "Short-term rental operators renting a home for fewer than 28 consecutive days "
            "must comply with municipal licensing rules.\n\n"
            f"{_POST_30K_PAD}\n\n"
            "# Principal Residence Requirement\n"
            "You can only rent your principal residence where you live and receive mail, "
            "bills, and tax notices.\n\n"
            "# Registration Eligibility\n"
            "Both homeowners and tenants may apply for a short-term rental registration "
            "number if they are at least 18 years old.\n\n"
            "# Application Steps\n"
            "Submit government identification, contact details, and emergency contact "
            "information through the online registration form.\n\n"
            "# Advertising Requirements\n"
            "Operators must display a valid city-issued registration number on every online "
            "listing and promotional advertisement.\n\n"
            "# Emergency Information\n"
            "Operators must provide guests with emergency contact details, a diagram of "
            "exits, and 911 instructions inside the unit.\n\n"
            "# Record Keeping\n"
            "Keep records of the number of nights rented and the nightly price charged "
            "for at least three years for compliance reviews.\n\n"
            "# Platform Obligations\n"
            "Short-term rental companies must hold a company licence and remove listings "
            "that lack a valid registration number.\n\n"
            "# Municipal Accommodation Tax (MAT)\n"
            "Registered operators must collect and remit the Municipal Accommodation Tax "
            "(MAT) on all short-term stays of less than 28 consecutive days. The MAT rate "
            "is 6 percent of the accommodation charge unless collected directly by a "
            "registered booking platform. Quarterly returns are due even when zero tax "
            "is collected.\n\n"
            "# Grounds for Revocation of Registrations\n"
            "The city may revoke or suspend a short-term rental registration when there are "
            "grounds to revoke, including false statements on an application, renting a unit "
            "that is not a principal residence, unpaid MAT remittances, or repeated bylaw "
            "convictions and noise complaints.\n\n"
            "# Tribunal Hearing and Appeal\n"
            "Before a registration revocation takes effect, the operator receives written "
            "notice and may request a hearing before the licensing tribunal within 14 days "
            "to contest the decision.\n\n"
            "# Reapplication Waiting Period\n"
            "After a registration is revoked, the operator is ineligible to reapply for "
            "a new registration at that address for one year.\n\n"
            "# Enforcement and Fines\n"
            "Operating without a valid registration or failing to follow bylaw provisions "
            "can result in fines up to $100,000 for individuals upon prosecution.\n\n"
            "# Privacy Notice\n"
            "Registration data is collected under municipal authority; aggregate listing "
            "counts are published on the open data portal without personal contact details."
        ),
    )
]


APARTMENT_EVAL_PAGES = [
    Page(
        url="https://portal.example/apartment-building-standards/",
        title="Apartment Building Standards",
        content_type="html",
        text=(
            "# Program Overview\n"
            "The apartment building standards program ensures residential rental buildings "
            "meet maintenance, safety, and communication obligations.\n\n"
            f"{_POST_30K_PAD}\n\n"
            "# Building Registration\n"
            "Owners of apartment buildings with three or more storeys and ten or more "
            "rental units must register annually and pay the per-unit registration fee.\n\n"
            "# Tenant Notification Boards\n"
            "Building owners must maintain an accessible notification board in a central "
            "lobby posting active work orders, service disruptions, and emergency contacts.\n\n"
            "# Tenant Service Requests\n"
            "Owners must log every tenant repair request and respond to urgent issues "
            "within 24 hours and non-urgent requests within seven days.\n\n"
            "# Cleaning and Maintenance Plan\n"
            "A documented cleaning schedule for common areas, hallways, lobbies, and "
            "garbage rooms must be posted and updated annually.\n\n"
            "# Heating Standards\n"
            "Building owners must maintain a minimum indoor air temperature of 21 degrees "
            "Celsius in all habitable rooms between September 15 and June 1.\n\n"
            "# Pest Management\n"
            "Owners must keep a pest management plan, inspect units within 72 hours of a "
            "report of cockroaches, rodents, or bedbugs, and hire licensed exterminators.\n\n"
            "# State of Good Repair Capital Plan\n"
            "Every registered building must keep a current capital plan listing major "
            "mechanical, roof, elevator, and structural components.\n\n"
            "# Evaluation Scoring Criteria\n"
            "Inspectors evaluate 20 building areas including elevators, balconies, fire "
            "safety, lighting, security, and interior maintenance on a 1 to 5 scale.\n\n"
            "# Evaluation Score Below 50% and Follow-Up Audit\n"
            "When a building receives an evaluation score of 50 percent or lower, the "
            "building owner must undergo a comprehensive follow-up audit. Inspectors issue "
            "orders to comply, reinspect deficiencies, and may levy remedial action fees "
            "or lay bylaw charges if poor conditions persist.\n\n"
            "# Evaluation Score Posting\n"
            "Buildings scoring above 50 percent are re-evaluated on a two- or three-year "
            "cycle depending on their score band, and scores are published publicly.\n\n"
            "# Administrative Fees\n"
            "Re-inspection fees apply when a building owner fails to resolve a property "
            "standards order by the compliance deadline.\n\n"
            "# Bylaw Penalties\n"
            "Failure to register or obey an order to comply is an offence subject to "
            "provincial offences court prosecution and monetary penalties."
        ),
    )
]


NEIGHBOURHOOD_PROFILES_PAGES = [
    Page(
        url="https://portal.example/neighbourhood-profiles/",
        title="Neighbourhood Profiles Methodology",
        content_type="html",
        text=(
            "# Geographic Boundaries\n"
            "Neighbourhood boundaries are built from census tracts to support consistent "
            "social planning comparisons across census cycles.\n\n"
            f"{_POST_30K_PAD}\n\n"
            "# Census Reference Period\n"
            "Demographic counts reflect the most recent national census questionnaire "
            "administered in May, while income variables refer to the preceding calendar year.\n\n"
            "# Data Suppression and Random Rounding\n"
            "To protect respondent confidentiality and privacy, census counts in small "
            "geographic areas are randomly rounded to a base of 5, and areas below minimum "
            "population thresholds are suppressed and hidden from published tables.\n\n"
            "# Visible Minority\n"
            "In the census glossary, Visible Minority refers to persons, other than "
            "Indigenous peoples, who are non-Caucasian in race or non-white in colour. "
            "Categories include South Asian, Chinese, Black, Filipino, Arab, Latin American, "
            "Southeast Asian, West Asian, Korean, and Japanese population groups.\n\n"
            "# Low-Income Measure (LIM-AT)\n"
            "The Low-Income Measure after tax (LIM-AT) is a fixed percentage (50 percent) "
            "of median adjusted after-tax household income, adjusted for household size.\n\n"
            "# Shelter-Cost-to-Income Ratio\n"
            "Shelter-cost-to-income ratio measures the proportion of average monthly total "
            "household income spent on shelter costs such as rent, mortgage, and utilities. "
            "Households spending 30 percent or more are classified above the affordability "
            "threshold.\n\n"
            "# Core Housing Need\n"
            "A household is in core housing need if its dwelling falls below adequacy, "
            "suitability, or affordability standards and acceptable local housing would "
            "cost 30 percent or more of before-tax income.\n\n"
            "# Mother Tongue vs Home Language\n"
            "Mother tongue is the first language learned at home in childhood and still "
            "understood; home language is the language spoken most often at home.\n\n"
            "# Commuting Mode\n"
            "Main mode of commuting records the primary travel method used to get to a "
            "usual place of work, including transit, car, walking, or cycling.\n\n"
            "# Immigration Generation Status\n"
            "Generation status classifies residents as first generation (born outside the "
            "country), second generation, or third generation or more.\n\n"
            "# Private Household Definition\n"
            "A private household consists of a person or group of persons occupying the "
            "same private dwelling who do not have a usual residence elsewhere."
        ),
    )
]


TRAFFIC_BYLAW_PDF_PAGES = [
    Page(
        url="https://portal.example/bylaws/chapter_950.pdf",
        title="chapter_950.pdf",
        content_type="pdf",
        text="\n".join(
            [
                "CHAPTER 950",
                "Traffic and Parking Municipal Code.",
                "ARTICLE I - Definitions",
                "Highway includes a common and public highway, street, avenue, or bridge.",
                "ARTICLE II - General Rules",
                "Drivers must obey official traffic control signals and posted regulatory signs.",
                "§ 950-16. Bicycle lanes.",
                "No person shall drive, stop, or park a motor vehicle in any designated "
                "bicycle lane except to enter or leave an adjacent driveway or curb lane "
                "where permitted by pavement markings.",
                "§ 950-25. Speed limits.",
                "The maximum rate of speed on local residential streets is 30 kilometres per "
                "hour unless a different speed limit sign is posted.",
                "§ 950-32. School zones.",
                "Reduced speed limits and stopping prohibitions apply in designated school "
                "zones during posted arrival and dismissal hours.",
                "§ 950-40. Permit parking.",
                "On-street overnight permit parking requires a valid residential parking "
                "permit displayed inside the front windshield.",
                "§ 950-45. Accessible parking.",
                "Only vehicles displaying an accessible parking permit may stop or stand "
                "in a designated accessible loading zone.",
                "§ 950-54. Towing of vehicles.",
                "A police officer or municipal parking enforcement officer may cause any "
                "vehicle parked or stopped in contravention of this chapter to be moved, "
                "towed, and impounded at the vehicle owner's expense.",
                "§ 950-60. Offences.",
                "Every person who contravenes any provision of this chapter is guilty of an "
                "offence and on conviction is liable to a fine as provided under the "
                "Provincial Offences Act.",
                "§ 950-75. Heavy trucks.",
                "Heavy trucks exceeding registered gross weight limits are prohibited on "
                "restricted residential highways outside scheduled delivery windows.",
                "SCHEDULE A: Designated Highways",
                "Lists arterial highways subject to rush-hour stopping prohibitions.",
                "APPENDIX A: Sign Standards",
                "Regulatory signs conform to the provincial manual of uniform traffic devices.",
            ]
        ),
    )
]


RESOURCE_README_PDF_PAGES = [
    Page(
        url="https://portal.example/files/cycling_permanent_counts_readme.pdf",
        title="cycling_permanent_counts_readme.pdf",
        content_type="pdf",
        text="\n".join(
            [
                "1.1 Purpose",
                "This readme explains the permanent cycling counter dataset, bin intervals, "
                "and quality control flags published as CSV resources.",
                "1.2 Sensor Methodology",
                "Permanent inductive loops and infrared detectors record directional bicycle "
                "volumes in 15-minute bins across multi-use trails and cycle tracks.",
                "2.1 Data Dictionary",
                "Fields include location_id, datetime_bin, volume_15min, direction, and "
                "quality_flag for each detector site.",
                "2.2 Missing Data Flags",
                "When a cycling sensor experiences a hardware outage, power failure, or "
                "snow obstruction, affected intervals are marked with a missing data flag "
                "rather than imputed as zero riders.",
                "2.3 Calibration Checks",
                "Manual video validation counts are conducted twice yearly to measure "
                "detector accuracy and seasonal drift.",
                "3.1 Coordinate Reference System",
                "Counter station coordinates are published in WGS 84 (EPSG:4326) decimal degrees.",
                "3.2 Revision History",
                "Version 2.0 added bi-directional lane separation and status codes.",
                "3.3 Contact Information",
                "Submit dataset questions through the open data portal feedback form.",
                "APPENDIX A: Quality Flag Codes",
                "Code 0 indicates verified count; code 1 indicates sensor maintenance outage; "
                "code 2 indicates partial bin dropout.",
                "APPENDIX B: Site Naming Conventions",
                "Station identifiers combine corridor prefix and cross-street abbreviation.",
            ]
        ),
    )
]


CORPORA = {
    "short-term-rentals": SHORT_TERM_RENTALS_PAGES,
    "apartment-eval": APARTMENT_EVAL_PAGES,
    "neighbourhood-profiles": NEIGHBOURHOOD_PROFILES_PAGES,
    "traffic-bylaw": TRAFFIC_BYLAW_PDF_PAGES,
    "cycling-readme": RESOURCE_README_PDF_PAGES,
}
