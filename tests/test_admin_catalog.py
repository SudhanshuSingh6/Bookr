"""Sub-phase 1.4: admin CRUD for cities, venues, screens, seat layouts and movies (FR3, FR4)."""

import pytest
from httpx import AsyncClient

from app.models.user import User
from tests.conftest import MakeUser, auth_headers


async def post(client: AsyncClient, admin: dict, path: str, body: dict, status: int = 201) -> dict:
    resp = await client.post(path, json=body, headers=admin)
    assert resp.status_code == status, resp.text
    return resp.json()


async def make_city(client, admin, name="Bengaluru") -> dict:
    return await post(client, admin, "/admin/cities", {"name": name})


async def make_venue(client, admin, city_id: int, name="PVR Orion") -> dict:
    body = {"city_id": city_id, "name": name, "address": "Rajajinagar", "timezone": "Asia/Kolkata"}
    return await post(client, admin, "/admin/venues", body)


async def make_screen(client, admin, venue_id: int, name="Audi 1") -> dict:
    return await post(client, admin, "/admin/screens", {"venue_id": venue_id, "name": name})


MOVIE = {"title": "Interstellar", "duration_min": 169, "language": "English", "genre": "Sci-Fi"}


# --- Full CRUD, one test per resource -----------------------------------------------------


async def test_city_crud(client: AsyncClient, admin: dict):
    city = await make_city(client, admin)
    assert city["name"] == "Bengaluru"

    assert (await client.get(f"/admin/cities/{city['id']}", headers=admin)).json() == city
    listed = (await client.get("/admin/cities", headers=admin)).json()
    assert [c["id"] for c in listed] == [city["id"]]

    resp = await client.put(f"/admin/cities/{city['id']}", json={"name": "Mysuru"}, headers=admin)
    assert resp.status_code == 200 and resp.json()["name"] == "Mysuru"

    assert (await client.delete(f"/admin/cities/{city['id']}", headers=admin)).status_code == 204
    gone = await client.get(f"/admin/cities/{city['id']}", headers=admin)
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "NOT_FOUND"


async def test_venue_crud_and_filter_by_city(client: AsyncClient, admin: dict):
    blr, mum = await make_city(client, admin), await make_city(client, admin, "Mumbai")
    venue = await make_venue(client, admin, blr["id"])
    await make_venue(client, admin, mum["id"], "INOX Nariman")
    assert venue["timezone"] == "Asia/Kolkata"

    in_blr = (await client.get(f"/admin/venues?city_id={blr['id']}", headers=admin)).json()
    assert [v["id"] for v in in_blr] == [venue["id"]]

    changed = {**venue, "address": "Malleshwaram"}
    changed.pop("id")
    resp = await client.put(f"/admin/venues/{venue['id']}", json=changed, headers=admin)
    assert resp.status_code == 200 and resp.json()["address"] == "Malleshwaram"

    assert (await client.delete(f"/admin/venues/{venue['id']}", headers=admin)).status_code == 204


async def test_screen_crud(client: AsyncClient, admin: dict):
    city = await make_city(client, admin)
    venue = await make_venue(client, admin, city["id"])
    screen = await make_screen(client, admin, venue["id"])

    resp = await client.put(
        f"/admin/screens/{screen['id']}",
        json={"venue_id": venue["id"], "name": "IMAX"},
        headers=admin,
    )
    assert resp.status_code == 200 and resp.json()["name"] == "IMAX"
    assert (await client.delete(f"/admin/screens/{screen['id']}", headers=admin)).status_code == 204


async def test_movie_crud(client: AsyncClient, admin: dict):
    movie = await post(client, admin, "/admin/movies", MOVIE)
    assert movie["duration_min"] == 169

    resp = await client.put(
        f"/admin/movies/{movie['id']}", json={**MOVIE, "duration_min": 170}, headers=admin
    )
    assert resp.json()["duration_min"] == 170
    assert (await client.delete(f"/admin/movies/{movie['id']}", headers=admin)).status_code == 204


# --- Constraints: the database decides, the API explains ------------------------------------


async def test_duplicate_names_are_409(client: AsyncClient, admin: dict):
    city = await make_city(client, admin)
    dup = await post(client, admin, "/admin/cities", {"name": "Bengaluru"}, status=409)
    assert dup["error"]["code"] == "ALREADY_EXISTS"

    venue = await make_venue(client, admin, city["id"])
    await make_screen(client, admin, venue["id"])
    await post(
        client, admin, "/admin/screens", {"venue_id": venue["id"], "name": "Audi 1"}, status=409
    )

    # Same screen name in a different venue is fine: uniqueness is per venue.
    other = await make_venue(client, admin, city["id"], "Cinepolis")
    await make_screen(client, admin, other["id"])


async def test_unknown_parent_is_422(client: AsyncClient, admin: dict):
    body = {"city_id": 999_999, "name": "X", "address": "Y", "timezone": "Asia/Kolkata"}
    err = await post(client, admin, "/admin/venues", body, status=422)
    assert err["error"]["code"] == "REFERENCE_NOT_FOUND"

    err = await post(
        client, admin, "/admin/screens", {"venue_id": 999_999, "name": "A"}, status=422
    )
    assert err["error"]["code"] == "REFERENCE_NOT_FOUND"


async def test_deleting_a_row_still_in_use_is_409(client: AsyncClient, admin: dict):
    city = await make_city(client, admin)
    venue = await make_venue(client, admin, city["id"])

    resp = await client.delete(f"/admin/cities/{city['id']}", headers=admin)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "IN_USE"
    # Nothing was deleted: the venue is still there.
    assert (await client.get(f"/admin/venues/{venue['id']}", headers=admin)).status_code == 200


@pytest.mark.parametrize("tz", ["Mars/Olympus", "+05:30", "IST", ""])
async def test_bad_timezone_is_422(client: AsyncClient, admin: dict, tz: str):
    city = await make_city(client, admin)
    body = {"city_id": city["id"], "name": "V", "address": "A", "timezone": tz}
    err = await post(client, admin, "/admin/venues", body, status=422)
    assert err["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    "bad",
    [{"duration_min": 0}, {"duration_min": -5}, {"title": ""}, {"unexpected": "field"}],
)
async def test_invalid_movie_is_422(client: AsyncClient, admin: dict, bad: dict):
    await post(client, admin, "/admin/movies", {**MOVIE, **bad}, status=422)


async def test_unknown_id_is_404_on_update_and_delete(client: AsyncClient, admin: dict):
    resp = await client.put("/admin/movies/999999", json=MOVIE, headers=admin)
    assert resp.status_code == 404
    assert (await client.delete("/admin/movies/999999", headers=admin)).status_code == 404


# --- Seat layouts ------------------------------------------------------------------------


async def make_screen_chain(client, admin) -> int:
    city = await make_city(client, admin)
    venue = await make_venue(client, admin, city["id"])
    return (await make_screen(client, admin, venue["id"]))["id"]


async def test_seat_layout_is_created_and_numbered(client: AsyncClient, admin: dict):
    screen_id = await make_screen_chain(client, admin)
    layout = {
        "rows": [
            {"row": "A", "count": 10, "seat_type": "REGULAR"},
            {"row": "B", "count": 10, "seat_type": "REGULAR"},
            {"row": "J", "count": 6, "seat_type": "RECLINER"},
        ]
    }
    resp = await client.post(f"/admin/screens/{screen_id}/seats", json=layout, headers=admin)
    assert resp.status_code == 200, resp.text
    seats = resp.json()

    assert len(seats) == 26
    row_j = [s for s in seats if s["row"] == "J"]
    assert [s["number"] for s in row_j] == [1, 2, 3, 4, 5, 6]
    assert {s["seat_type"] for s in row_j} == {"RECLINER"}

    got = await client.get(f"/admin/screens/{screen_id}/seats", headers=admin)
    assert got.json() == seats


async def test_seat_layout_replace_is_all_or_nothing(client: AsyncClient, admin: dict):
    screen_id = await make_screen_chain(client, admin)
    url = f"/admin/screens/{screen_id}/seats"
    await client.post(url, json={"rows": [{"row": "A", "count": 5}]}, headers=admin)

    replaced = await client.post(url, json={"rows": [{"row": "Z", "count": 3}]}, headers=admin)
    assert [(s["row"], s["number"]) for s in replaced.json()] == [("Z", 1), ("Z", 2), ("Z", 3)]

    # An invalid layout is rejected before anything is touched: the old seats remain.
    bad = await client.post(url, json={"rows": [{"row": "A", "count": 5}] * 2}, headers=admin)
    assert bad.status_code == 422
    assert len((await client.get(url, headers=admin)).json()) == 3


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"row": "a", "count": 5}],  # rows are upper-case letters
        [{"row": "A", "count": 0}],
        [{"row": "A", "count": 51}],
        [{"row": "A", "count": 5, "seat_type": "VIP"}],
    ],
)
async def test_invalid_seat_layout_is_422(client: AsyncClient, admin: dict, rows: list):
    screen_id = await make_screen_chain(client, admin)
    resp = await client.post(
        f"/admin/screens/{screen_id}/seats", json={"rows": rows}, headers=admin
    )
    assert resp.status_code == 422


async def test_seat_layout_for_unknown_screen_is_404(client: AsyncClient, admin: dict):
    resp = await client.post(
        "/admin/screens/999999/seats", json={"rows": [{"row": "A", "count": 1}]}, headers=admin
    )
    assert resp.status_code == 404


# --- Access control ----------------------------------------------------------------------

ADMIN_ROUTES = [
    ("GET", "/admin/cities"),
    ("POST", "/admin/cities"),
    ("PUT", "/admin/cities/1"),
    ("DELETE", "/admin/cities/1"),
    ("POST", "/admin/venues"),
    ("POST", "/admin/screens"),
    ("POST", "/admin/movies"),
    ("GET", "/admin/screens/1/seats"),
    ("POST", "/admin/screens/1/seats"),
]


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
async def test_admin_routes_reject_normal_users_and_anonymous(
    client: AsyncClient, make_user: MakeUser, method: str, path: str
):
    user_headers = auth_headers(await make_user())

    as_user = await client.request(method, path, json={}, headers=user_headers)
    assert as_user.status_code == 403
    assert as_user.json()["error"]["code"] == "FORBIDDEN"

    anonymous = await client.request(method, path, json={})
    assert anonymous.status_code == 401


async def test_demoted_admin_loses_access_immediately(
    client: AsyncClient, make_user: MakeUser, db_session
):
    # The role is read from the database on every request, not stored in the token.
    admin_user = await make_user(role="admin")
    headers = auth_headers(admin_user)
    assert (await client.get("/admin/cities", headers=headers)).status_code == 200

    user = await db_session.get(User, admin_user.id)
    user.role = "user"
    await db_session.commit()

    assert (await client.get("/admin/cities", headers=headers)).status_code == 403
