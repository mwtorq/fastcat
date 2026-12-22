CREATE OR ALTER VIEW [sAKC].[vwResults] AS
	SELECT TOP 10000000
		e.Year,
		e.EventDate,
		e.EventNumber,
		e.EventName,
		e.EventLocation,
		e.EventAddress,
		e.City,
		e.State,
		e.Location,
		e.TotalStarters,
		d.DogName,
		d.Breed,
		d.AKCDogID,
		d.Owner,
		d.DogProfile,
		r.Speed,
		r.Time,
		r.Points,
		r.Handicap,
		r.MPHAvg,
		r.Ranking
	FROM [FastCAT].[sAKC].[Results] r (NOLOCK)
	JOIN [FastCAT].[sAKC].[Events] e (NOLOCK) ON r.EventID = e.EventID
	JOIN [FastCAT].[sAKC].[Dogs] d (NOLOCK) ON r.DogsID = d.DogsID
	ORDER BY e.Year, e.EventDate, e.EventName, d.Breed, d.DogName
