import pickle
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_tz
from typing import Any

import pytest
from django.utils import timezone

from catalog.models import Item, Movie, People, PeopleType
from common.models.jsondata import (
    DateField,
    DateTimeField,
    EncryptedTextField,
    JSONField,
    JSONFieldMixin,
    TimeField,
    _get_crypter,
    decrypt_str,
    encrypt_str,
)
from mastodon.models import MastodonAccount


class TestEncryptDecrypt:
    def test_roundtrip(self):
        original = "hello world"
        encrypted = encrypt_str(original)
        assert encrypted != original
        decrypted = decrypt_str(encrypted)
        assert decrypted == original

    def test_empty_string(self):
        encrypted = encrypt_str("")
        decrypted = decrypt_str(encrypted)
        assert decrypted == ""

    def test_unicode_roundtrip(self) -> None:
        original = "你好，世界！ café 日本語"
        encrypted = encrypt_str(original)
        decrypted = decrypt_str(encrypted)
        assert decrypted == original

    def test_reads_values_encrypted_with_standard_alphabet_key(
        self, settings: Any
    ) -> None:
        # Both tokens come from cryptography 50 with keys built by b64encode;
        # the digest of each secret has "+" or "/" in standard base64.
        settings.SECRET_KEY = "test"
        settings.SECRET_KEY_FALLBACKS = ["old-fallback-key"]
        crypter = _get_crypter()
        primary = b"gAAAAABrLivpUP9NRwDrcXSUue9Md5g5l9LkmX5mAv1EIGs8s7lCrNOlFUImPOoWIo38j9vWlqdkG51oHGohipcs_FfA7BLfEZ2t3orjYD4hAhFbDgaCz5Y="
        fallback = b"gAAAAABrLivpoP1k3aS-1w5ekDY4dAZNCoc9KuzbaFnlLw41vgSx5e_rvcd2dsmO-RcNuaKphvRUhlbjZPXmti1C9lgVjNvfUA=="
        assert crypter.decrypt(primary).decode() == "access-token-中"
        assert crypter.decrypt(fallback) == b"fallback"


class TestEncryptedTextField:
    def setup_method(self):
        self.field = EncryptedTextField()

    def test_to_json_with_value(self):
        result = self.field.to_json("secret")
        assert result is not None
        assert result != "secret"
        # verify we can decrypt it
        assert decrypt_str(result) == "secret"

    def test_to_json_with_none(self):
        result = self.field.to_json(None)
        assert result is None

    def test_to_json_with_empty_string(self):
        result = self.field.to_json("")
        assert result is None

    def test_from_json_with_value(self):
        encrypted = encrypt_str("secret")
        result = self.field.from_json(encrypted)
        assert result == "secret"

    def test_from_json_with_none(self):
        result = self.field.from_json(None)
        assert result is None

    def test_from_json_with_empty_string(self):
        result = self.field.from_json("")
        assert result is None


class TestDateField:
    def setup_method(self):
        self.field = DateField()

    def test_to_json_with_date(self):
        d = date(2024, 1, 15)
        assert self.field.to_json(d) == "2024-01-15"

    def test_to_json_with_datetime(self):
        dt = datetime(2024, 1, 15, 12, 30)
        assert self.field.to_json(dt) == "2024-01-15"

    def test_to_json_with_string(self):
        result = self.field.to_json("2024-01-15")
        assert result == "2024-01-15"

    def test_to_json_with_none(self):
        result = self.field.to_json(None)
        assert result is None

    def test_to_json_with_empty_string(self):
        result = self.field.to_json("")
        assert result is None

    def test_from_json_with_value(self):
        result = self.field.from_json("2024-01-15")
        assert result == date(2024, 1, 15)

    def test_from_json_with_none(self):
        result = self.field.from_json(None)
        assert result is None


class TestDateTimeField:
    def setup_method(self):
        self.field = DateTimeField()

    def test_to_json_with_aware_datetime(self) -> None:
        dt = datetime(2024, 1, 15, 12, 30, 45, 123456, dt_tz(timedelta(hours=5)))
        assert self.field.to_json(dt) == "2024-01-15T12:30:45.123456+05:00"

    def test_to_json_with_naive_datetime(self) -> None:
        dt = datetime(2024, 1, 15, 12, 30)
        with timezone.override(dt_tz(timedelta(hours=8))):
            assert self.field.to_json(dt) == "2024-01-15T12:30:00+08:00"

    def test_to_json_with_date(self) -> None:
        d = date(2024, 1, 15)
        with timezone.override(dt_tz.utc):
            assert self.field.to_json(d) == "2024-01-15T00:00:00+00:00"

    def test_to_json_with_valid_string(self) -> None:
        with timezone.override(dt_tz.utc):
            assert self.field.to_json("2024-01-15") == "2024-01-15T00:00:00+00:00"

    def test_to_json_with_invalid_string(self):
        with pytest.raises(ValueError, match="invalid datetime format"):
            self.field.to_json("not-a-date")

    def test_from_json_with_value(self) -> None:
        result = self.field.from_json("2024-01-15T12:30:00+00:00")
        assert result == datetime(2024, 1, 15, 12, 30, tzinfo=dt_tz.utc)

    def test_from_json_with_none(self):
        result = self.field.from_json(None)
        assert result is None

    def test_from_json_with_empty_string(self):
        result = self.field.from_json("")
        assert result is None


class TestTimeField:
    def setup_method(self):
        self.field = TimeField()

    def test_to_json_with_aware_time(self) -> None:
        t = time(12, 30, 0, tzinfo=dt_tz.utc)
        assert self.field.to_json(t) == "12:30:00+00:00"

    def test_to_json_with_naive_time(self) -> None:
        t = time(12, 30, 0)
        with timezone.override(dt_tz(timedelta(hours=8))):
            assert self.field.to_json(t) == "12:30:00+08:00"

    def test_to_json_with_none(self):
        result = self.field.to_json(None)
        assert result is None

    def test_from_json_with_value(self) -> None:
        result = self.field.from_json("12:30:00")
        assert result == time(12, 30)

    def test_from_json_with_none(self):
        result = self.field.from_json(None)
        assert result is None

    def test_from_json_with_empty_string(self):
        result = self.field.from_json("")
        assert result is None


class TestChildModelFieldBinding:
    """Virtual fields on a multi-table child point at the JSON column's model."""

    def test_model_is_json_column_owner(self):
        assert Item._meta.get_field("localized_title").model is Item
        assert Movie._meta.get_field("localized_title").model is Item
        orig_title = Movie._meta.get_field("orig_title")
        assert isinstance(orig_title, JSONFieldMixin)
        assert orig_title.model is Item
        assert orig_title.attached_model is Movie

    def test_proxy_model_is_unchanged(self):
        field = MastodonAccount._meta.get_field("access_token")
        assert isinstance(field, JSONFieldMixin)
        assert field.model is MastodonAccount
        assert field.attached_model is MastodonAccount

    def test_formfield_uses_attached_model(self):
        field = Movie._meta.get_field("localized_title")
        assert isinstance(field, JSONField)
        formfield = field.formfield()
        assert formfield is not None
        assert getattr(formfield.widget, "model_name") == "Movie"

    def test_pickle_reloads_attached_copy(self):
        for name in ("orig_title", "localized_title"):
            field = Movie._meta.get_field(name)
            assert pickle.loads(pickle.dumps(field)) is field
        query = Movie.objects.values("orig_title").query
        assert str(pickle.loads(pickle.dumps(query))) == str(query)


@pytest.mark.django_db(databases="__all__")
class TestChildModelLookups:
    """Lookups on virtual fields of Item subclasses must join catalog_item."""

    def _movies(self):
        movie = Movie.objects.create(
            title="Movie A",
            orig_title="Orig A",
            localized_title=[{"lang": "en", "text": "Movie A"}],
        )
        other = Movie.objects.create(
            title="Movie B",
            orig_title="Orig B",
            localized_title=[{"lang": "en", "text": "Movie B"}],
        )
        return movie, other

    def test_field_declared_on_child(self):
        movie, _ = self._movies()
        assert list(Movie.objects.filter(orig_title="Orig A")) == [movie]

    def test_field_inherited_from_parent(self):
        movie, other = self._movies()
        qs = Movie.objects.filter(
            is_deleted=False,
            merged_to_item__isnull=True,
            localized_title__contains=[{"text": "Movie A"}],
        ).exclude(pk=other.pk)[:5]
        assert list(qs) == [movie]

    def test_count_and_values_join_parent(self):
        movie, _ = self._movies()
        qs = Movie.objects.filter(orig_title="Orig A")
        assert qs.count() == 1
        assert list(qs.values_list("pk", flat=True)) == [movie.pk]

    def test_base_model_lookup(self):
        movie, _ = self._movies()
        qs = Item.objects.filter(localized_title__contains=[{"text": "Movie A"}])
        assert list(qs) == [movie]

    def test_people_localized_name(self):
        person = People.objects.create(
            people_type=PeopleType.PERSON,
            localized_name=[{"lang": "en", "text": "Some One"}],
        )
        qs = People.objects.filter(localized_name__contains=[{"text": "Some One"}])
        assert list(qs) == [person]
