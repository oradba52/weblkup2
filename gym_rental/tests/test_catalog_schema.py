from app.schemas.catalog import CatalogCreateForm, CatalogUpdateForm


def test_catalog_create_accepts_real_swimsuit_sizes():
    for size in (98, 104, 116, 132, 156):
        data = CatalogCreateForm(
            name="Swimsuit", size=size, price=2000, type="rent", has_rhinestones=False
        )
        assert data.size == size
        assert data.has_rhinestones is False


def test_catalog_update_accepts_size_156_and_rhinestones():
    data = CatalogUpdateForm(
        name="Swimsuit", size=156, price=2800, type="rent", has_rhinestones=True
    )
    assert data.has_rhinestones is True
