import os, requests


r = requests.get(

    "https://dev518991.service-now.com/",
    auth=(os.environ["SN_USER"], os.environ["SN_PASS"]),
    headers={"Accept": "application/json"},
    params={
        "sysparm_query": "numberININC0010002,INC0010004",
        "sysparm_fields": "number,short_description,state,assigned_to",
        "sysparm_display_value": "true",
    },
    timeout=30,
    
)
print("I am printing ")

print(r.status_code, r.text)