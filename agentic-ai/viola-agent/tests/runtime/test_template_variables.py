from main import _quotation_template_variables


def test_quotation_template_variables_omit_blank_values():
    variables = _quotation_template_variables(
        {
            "quotation_id": "Q202607-0002",
            "quotation_title": "",
            "client_name": "Client Name",
            "project_name": None,
            "quotation_amount": "",
            "updated_at": "",
        }
    )

    assert variables == {
        "1": "Q202607-0002",
        "3": "Client Name",
    }


def test_quotation_template_variables_sanitize_whitespace_and_preserve_zero_amount():
    variables = _quotation_template_variables(
        {
            "quotation_id": " Q202607-0002\n",
            "quotation_title": "Kitchen\nRenovation",
            "client_name": "  Client Name  ",
            "project_name": "ABC     Project",
            "quotation_amount": "0",
            "updated_at": "2026-07-20T04:38:03.850919+00:00",
        }
    )

    assert variables == {
        "1": "Q202607-0002",
        "2": "Kitchen Renovation",
        "3": "Client Name",
        "4": "ABC Project",
        "5": "$0.00",
        "6": "2026-07-20",
    }