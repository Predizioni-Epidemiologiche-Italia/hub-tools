import os
import pandas as pd 
import os 
import json
from datetime import date
from isoweek import Week
import argparse

# Authentication remains the source of registered team/model names. Internal
# test teams are excluded here rather than adding ensemble policy to that file.
EXCLUDED_ENSEMBLE_TEAMS = {"TestTeam"}
AUTHENTICATION_MAPPING = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", ".github", "scripts",
    "request_authentication", "authenticate-mapping.json"
)


def load_ensemble_models(mapping_path=AUTHENTICATION_MAPPING):
    with open(mapping_path, encoding="utf-8") as mapping_file:
        mapping = json.load(mapping_file)
    if not isinstance(mapping, dict) or not isinstance(mapping.get("teams"), list):
        raise ValueError("Authentication mapping must contain a 'teams' list")
    models, seen = [], set()
    for team in mapping["teams"]:
        if not isinstance(team, dict) or not isinstance(team.get("name"), str) or not team["name"].strip():
            raise ValueError("Each registered team must have a nonempty name")
        if team["name"] in EXCLUDED_ENSEMBLE_TEAMS:
            continue
        if not isinstance(team.get("models"), list):
            raise ValueError(f"Invalid model list for team {team['name']}")
        for model in team["models"]:
            if not isinstance(model, str) or not model.strip():
                raise ValueError(f"Invalid model name for team {team['name']}")
            identifier = f"{team['name']}-{model}"
            if identifier not in seen:
                seen.add(identifier)
                models.append(identifier)
    if not models:
        raise ValueError("No ensemble candidates in the authentication mapping")
    return models


parser = argparse.ArgumentParser()
parser.add_argument('--team_abbr', default="Influcast")
parser.add_argument('--model_abbr', default="Ensemble")
parser.add_argument('--year-week', help='Explicit ISO forecasting week, YYYY_WW')

args = parser.parse_args()
model_abbr = str(args.model_abbr)
team_abbr = str(args.team_abbr)

path = "https://raw.githubusercontent.com/Predizioni-Epidemiologiche-Italia/Influcast/main/previsioni/"

models = load_ensemble_models()
print(f"Ensemble candidates ({len(models)}): {', '.join(models)}")

# compute year_week 
iso_year, iso_week, _ = date.today().isocalendar()
week = (Week.fromstring(args.year_week.replace('_', 'W'))
        if args.year_week else Week(iso_year, iso_week) - 2)
if week.week < 10: 
    year_week = str(week.year) + "_0" + str(week.week)
else: 
    year_week = str(week.year) + "_" + str(week.week)

model_predictions = pd.DataFrame() 
for model in models: 
    try: 
        df_model = pd.read_csv(os.path.join(path, model, year_week + ".csv"))
        df_model["model"] = model
        model_predictions = pd.concat((model_predictions, df_model), ignore_index=True)
    except: 
        print("Not found: ", model)

ensemble_keys = ["anno", "settimana", "luogo", "tipo_valore", "id_valore", "orizzonte", "target"]

# Match the quantile precision used in evaluation before computing model averages.
quantile_rows = model_predictions["tipo_valore"].eq("quantile")
model_predictions.loc[quantile_rows, "id_valore"] = (
    model_predictions.loc[quantile_rows, "id_valore"].round(9)
)
model_quantile_keys = ["model", *ensemble_keys]
quantile_predictions = model_predictions.loc[quantile_rows]
duplicates = quantile_predictions.duplicated(subset=model_quantile_keys, keep=False)
if duplicates.any():
    examples = quantile_predictions.loc[duplicates, model_quantile_keys].drop_duplicates().head(5)
    raise ValueError(
        f"Duplicate quantiles after rounding to 9 decimal places for {year_week}:\n"
        f"{examples.to_string(index=False)}"
    )

ensemble_predictions = model_predictions.groupby(ensemble_keys, as_index=False).mean(numeric_only=True)

ensemble_predictions.to_csv(f"./repo/previsioni/{team_abbr}-{model_abbr}/{year_week}.csv", index=False)


unique_horizons = model_predictions.orizzonte.unique()
unique_regions = model_predictions.luogo.unique()
unique_targets = model_predictions.target.unique()

ensemble_members = [{"target": []}]
for target in unique_targets:
    temp_dict_target = {}
    temp_dict_target["id"] = target  
    temp_dict_target["regions"] = []  

    for region in unique_regions:
        temp_dict_reg = {}
        temp_dict_reg["id"] = region
        temp_dict_reg["members"] = []
        for horizon in unique_horizons:
            temp_dict_reg["members"].append({"horizon": int(horizon), 
                                             "models": list(model_predictions.loc[(model_predictions.luogo == region) & \
                                                                                  (model_predictions.orizzonte == horizon) & \
                                                                                  (model_predictions.target == target)].model.unique())})
        temp_dict_target["regions"].append(temp_dict_reg)
              
    ensemble_members[0]["target"].append(temp_dict_target)


with open(f"./repo/.github/logs/ensemble-members/{year_week}.json", "w") as file:
    json.dump(ensemble_members, file)


env_file = os.getenv('GITHUB_OUTPUT')
with open(env_file, "a") as outenv:
   outenv.write (f"ensemble_file={year_week}.csv")
